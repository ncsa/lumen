#!/usr/bin/env bash
# Minimal Lumen client with curl and jq.
#
# Usage:
#   ./lumen_curl.sh models
#   ./lumen_curl.sh usage
#   ./lumen_curl.sh chat "your prompt" [--model M] [--stream]
#
# Configuration: environment variables win over the [lumen] section of
# $LUMEN_CONFIG_DIR/config.ini (default ~/.config/lumen/config.ini), which
# ./lumen.sh writes at login (base_url, api_key); chat_model is added by hand:
#   LUMEN_BASE_URL   (base_url)    required, e.g. http://localhost:5001
#   LUMEN_API_KEY    (api_key)     required
#   LUMEN_CHAT_MODEL (chat_model)  default qwen3.8-27b
set -u -o pipefail

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n 's/^# \{0,1\}//; 4,7p' "$0"
  exit "${1:-0}"
}

# Print the value of <key> in the [lumen] section of config.ini (nothing if absent).
ini_get() {
  [ -r "${LUMEN_INI}" ] || return 0
  awk -v want="$1" '
    /^[ \t]*\[/ { insec = ($0 ~ /^[ \t]*\[lumen\][ \t]*$/); next }
    insec && !/^[ \t]*[#;]/ && match($0, /[=:]/) {
      k = substr($0, 1, RSTART - 1); v = substr($0, RSTART + 1)
      gsub(/^[ \t]+|[ \t\r]+$/, "", k); gsub(/^[ \t]+|[ \t\r]+$/, "", v)
      if (k == want) { print v; exit }
    }
  ' "${LUMEN_INI}"
}
LUMEN_INI="${LUMEN_CONFIG_DIR:-${HOME}/.config/lumen}/config.ini"

# The environment wins over config.ini.
BASE_URL="${LUMEN_BASE_URL:-$(ini_get base_url)}"
BASE_URL="${BASE_URL%/}"
API_KEY="${LUMEN_API_KEY:-$(ini_get api_key)}"
CHAT_MODEL="${LUMEN_CHAT_MODEL:-$(ini_get chat_model)}"
CHAT_MODEL="${CHAT_MODEL:-qwen3.8-27b}"

# The Authorization header goes to curl through a file descriptor, not the
# command line, so the API key does not show up in `ps`.
auth_header() { printf 'Authorization: Bearer %s\n' "${API_KEY}"; }

# call METHOD PATH [JSON]: send one request to ${BASE_URL}/v1${PATH} and print
# the response body; exit with the status and body on anything but 2xx.
call() {
  local data=() out status body
  [ $# -ge 3 ] && data=(--data-binary "$3")
  out=$(curl -sS -X "$1" -H @<(auth_header) -H 'Content-Type: application/json' \
    ${data[@]+"${data[@]}"} -w '\n%{http_code}' "${BASE_URL}/v1$2") || die "cannot reach ${BASE_URL}"
  status="${out##*$'\n'}"
  body="${out%$'\n'*}"
  case "${status}" in
    2*) printf '%s\n' "${body}" ;;
    *) die "HTTP ${status} from $2: ${body:0:500}" ;;
  esac
}

# stream JSON: POST it to /v1/chat/completions and print each token as its
# server-sent event ("data: {json}") arrives, until "data: [DONE]".
stream() {
  {
    curl -sS -N --fail-with-body -X POST -H @<(auth_header) \
      -H 'Content-Type: application/json' --data-binary "$1" \
      "${BASE_URL}/v1/chat/completions"
    printf '\n__curl_exit=%s\n' "$?"
  } | {
    err=""
    while IFS= read -r line; do
      line="${line%$'\r'}"
      case "${line}" in
        "data: [DONE]" | "data:[DONE]") break ;;
        # A failure after the 200 (upstream or billing) arrives as an event
        # with a top-level "error" object, followed by [DONE].
        data:*) jq -j 'if .error != null
                       then "Error: \(.error.message? // .error)\n" | halt_error(1)
                       else .choices[]?.delta.content // empty end' <<<"${line#data:}" \
                  || { echo; exit 1; } ;;
        __curl_exit=0) ;;
        __curl_exit=*) die "request to /chat/completions failed (curl exit ${line#__curl_exit=}): ${err:0:500}" ;;
        "") ;;
        *) err+="${line}" ;;  # an error body (HTTP 4xx/5xx), not an event
      esac
    done
    echo
  }
  # The reader's status decides: curl can see SIGPIPE once the reader stops at [DONE].
  return "${PIPESTATUS[1]}"
}

[ $# -ge 1 ] || usage 1
command="$1"; shift
prompt="" model="${CHAT_MODEL}" streaming=false
case "${command}" in
  models | usage) [ $# -eq 0 ] || usage 1 ;;
  chat)
    while [ $# -gt 0 ]; do
      case "$1" in
        --model) [ $# -ge 2 ] || usage 1; model="$2"; shift 2 ;;
        --stream) streaming=true; shift ;;
        -h | --help) usage 0 ;;
        *) [ -z "${prompt}" ] || usage 1; prompt="$1"; shift ;;
      esac
    done
    [ -n "${prompt}" ] || usage 1
    ;;
  -h | --help) usage 0 ;;
  *) usage 1 ;;
esac

command -v curl >/dev/null || die "curl is required"
command -v jq >/dev/null || die "jq is required (https://jqlang.org/download/)"
if [ -z "${BASE_URL}" ] || [ -z "${API_KEY}" ]; then
  die "LUMEN_BASE_URL and LUMEN_API_KEY must be set (in the environment or in ${LUMEN_INI}). Run ./lumen.sh to log in."
fi

case "${command}" in
  models) call GET /models | jq -r '.data[].id' ;;
  usage) call GET /usage | jq . ;;
  chat)
    payload=$(jq -n --arg model "${model}" --arg prompt "${prompt}" --argjson stream "${streaming}" \
      '{model: $model, messages: [{role: "user", content: $prompt}], stream: $stream}')
    if "${streaming}"; then
      stream "${payload}"
    else
      call POST /chat/completions "${payload}" | jq -r '.choices[0].message.content'
    fi
    ;;
esac
