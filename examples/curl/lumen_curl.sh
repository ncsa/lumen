#!/usr/bin/env bash
# Stream a chat answer from Lumen with curl, using jq to pull the text out of
# each server-sent event.
#
#   export LUMEN_BASE_URL=https://lumen.example.edu
#   export LUMEN_API_KEY=sk_...
#   export LUMEN_CHAT_MODEL=your-chat-model   # optional, default qwen3.8-27b
#   ./lumen_curl.sh "Say hello"
set -euo pipefail

: "${LUMEN_BASE_URL:?is not set, run ./lumen.sh to log in}"
: "${LUMEN_API_KEY:?is not set, run ./lumen.sh to log in}"
MODEL="${LUMEN_CHAT_MODEL:-qwen3.8-27b}"
PROMPT="${1:-Say hello in three words}"

BODY=$(jq -n --arg model "${MODEL}" --arg prompt "${PROMPT}" \
  '{model: $model, stream: true, messages: [{role: "user", content: $prompt}]}')

# -N prints each event as it arrives; --fail-with-body exits non-zero on an
# HTTP error. The Authorization header is read from a file descriptor so the
# key does not show up in `ps`.
curl -sS -N --fail-with-body "${LUMEN_BASE_URL%/}/v1/chat/completions" \
  -H @<(printf 'Authorization: Bearer %s\n' "${LUMEN_API_KEY}") \
  -H 'Content-Type: application/json' \
  -d "${BODY}" |
  while IFS= read -r line; do
    line="${line%$'\r'}"
    case "${line}" in
      "" | "data: [DONE]" | "data:[DONE]") ;;
      # One "data: {json}" event per chunk. A failure after the answer started
      # (upstream or billing) arrives as an event with an "error" object.
      data:*) jq -j 'if .error != null
                     then "Error: \(.error.message? // .error)\n" | halt_error(1)
                     else .choices[]?.delta.content // empty end' <<<"${line#data:}" \
                || { echo; exit 1; } ;;
      *) printf '%s\n' "${line}" >&2 ;;  # an HTTP error body
    esac
  done
echo
