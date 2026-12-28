#!/usr/bin/env bash
# Lumen CLI login (OAuth device flow) + model catalog sync into the opencode
# config (opencode.json or opencode.jsonc) and, with --copilot, the GitHub
# Copilot CLI config (~/.copilot/providers.json).
set -euo pipefail

RC_BLOCK_BEGIN="# >>> lumen >>>"
RC_BLOCK_END="# <<< lumen <<<"

usage() {
  cat <<'EOF'
usage: lumen.sh [-s SERVER] [-k|--keyname NAME] [-p|--project PROJECT]
                [--author LABEL]
                [--client-id ID] [--ttl DURATION] [--opencode | --no-opencode]
                [--copilot | --no-copilot] [--shell | --no-shell] [--embed-key]
                [--relogin] [--aliases | --no-aliases] [-h|--help]

  -s, --server URL     Lumen base URL (default: $LUMEN_BASE_URL or
                       https://lumen.ncsa.illinois.edu)
  -k, --keyname NAME   Name for the requested API key (default: opencode)
  -p, --project PROJECT
                       Request a key for a project (its UUID or exact name)
                       instead of a personal key. The approving account must
                       be a member of the project. A stored key is reused
                       only if it was issued for the same project (or, without
                       --project, as a personal key); otherwise a new key is
                       requested
      --author LABEL   Label stored with the request (default: $USER)
      --client-id ID   client_id sent to Lumen (default: lumen-cli)
      --ttl DURATION   Ask for a key that expires after DURATION: 0 (never)
                       or a number of hours, days or weeks, e.g. 12h, 30d,
                       8w (default: the server's default). Only used when a
                       new key is requested; the approver can change it
      --opencode       Sync the model catalog into the opencode config
                       (default): $OPENCODE_CONFIG, else
                       ~/.config/opencode/opencode.json, else
                       ~/.config/opencode/opencode.jsonc, created if missing
      --no-opencode    Leave the opencode config untouched. With no
                       Copilot sync either, only authenticate and store
                       the key
      --copilot        Also sync the Lumen provider and models into the
                       Copilot CLI config: $COPILOT_HOME/providers.json,
                       default ~/.copilot/providers.json (key embedded,
                       mode 600). Once it holds a "lumen" provider, later
                       runs keep it up to date without this flag
      --no-copilot     Leave the Copilot CLI config untouched this run
      --shell          Write the key and server into your shell's rc file
                       (default)
      --no-shell       Leave the shell rc file untouched; the key is still
                       kept in keys.json and config.ini
      --embed-key      Also write the key itself into the opencode config
                       (mode 600), for apps that don't read your shell rc.
                       Once embedded, later runs keep it up to date
      --relogin        Request a new key even if one is stored; the newly
                       issued key always replaces the stored one
      --aliases        Include alias entries when syncing models (default)
      --no-aliases     Skip alias entries when syncing models

An $LUMEN_API_KEY from the environment (or the rc-file block) is only used
for the server it was issued for ($LUMEN_BASE_URL, default: the production
server), so keys are never sent to the wrong server. Because the login writes
both variables, a plain run targets the server you last logged in to.

-s always wins: the rc block and the opencode config are switched to that
server. Without -s, the server in the opencode config is used; if it, or a
key embedded there, disagrees with $LUMEN_BASE_URL, $LUMEN_API_KEY or
keys.json, the run stops (--relogin replaces a mismatching key).
The login also writes base_url and api_key into the [lumen] section of
config.ini next to keys.json (mode 600); scripts/claude.sh and examples/rag/rag.py
read it, along with chat_model and embed_model, which you can add by hand.
The options you pass (--shell/--no-shell, --opencode/--no-opencode,
--copilot/--no-copilot, --aliases/--no-aliases, --embed-key) are saved there
too (shell, opencode, copilot, aliases, embed_key = true/false) and are the
defaults of the next run; an option on the command line always wins. Edit the
file to change them back.
Environment: LUMEN_API_KEY, LUMEN_BASE_URL, OPENCODE_CONFIG, COPILOT_HOME,
LUMEN_CONFIG_DIR.
EOF
}

die() { echo "lumen.sh: $*" >&2; exit 1; }

# Strips control characters so text from the server (or a bad URL) cannot
# send terminal escape sequences to the user's terminal.
sanitize() { printf '%s' "$1" | tr -d '\000-\037\177'; }

# One rule for every key source: login response, keys.json, LUMEN_API_KEY.
KEY_RE='^sk_[A-Za-z0-9_-]+$'

DEFAULT_SERVER="https://lumen.ncsa.illinois.edu"
SERVER="${LUMEN_BASE_URL:-$DEFAULT_SERVER}"
KEYNAME="opencode"
AUTHOR="${USER:-$(id -un)}"
CLIENT_ID="lumen-cli"
TTL=""
PROJECT=""
# Prints the value of key $1 in the [lumen] section of config.ini, or nothing.
ini_get() {
  local ini="${LUMEN_CONFIG_DIR:-"${HOME:-}/.config/lumen"}/config.ini"
  [[ -r "$ini" ]] || return 0
  # shellcheck disable=SC2016  # awk program, expanded by awk, not the shell
  awk -v want="$1" '
    /^[ \t]*\[/ { insec = ($0 ~ /^[ \t]*\[lumen\][ \t]*$/); next }
    insec && !/^[ \t]*[#;]/ && match($0, /[=:]/) {
      k = substr($0, 1, RSTART - 1); v = substr($0, RSTART + 1)
      gsub(/^[ \t]+|[ \t\r]+$/, "", k); gsub(/^[ \t]+|[ \t\r]+$/, "", v)
      if (k == want) { print v; exit }
    }
  ' "$ini"
}
# Prints 1 or 0 for a true/false value of key $1 in config.ini, else $2.
ini_bool() {
  case "$(ini_get "$1" | tr '[:upper:]' '[:lower:]')" in
    true|yes|on|1) printf 1 ;;
    false|no|off|0) printf 0 ;;
    *) printf '%s' "$2" ;;
  esac
}

# The on/off options default to what config.ini remembers from earlier runs
# (the built-in default when it holds nothing); an option on the command line
# wins and is remembered in PERSIST, written once the run succeeds.
OPENCODE=$(ini_bool opencode 1)
COPILOT=$(ini_bool copilot "")
SHELL_RC=$(ini_bool shell 1)
EMBED_KEY=$(ini_bool embed_key 0)
ALIASES=$(ini_bool aliases 1)
EMBED_KEY_EXPLICIT=0
PERSIST=()
RELOGIN=0
SERVER_EXPLICIT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -s|--server)   SERVER="${2:?missing value for $1}"; SERVER_EXPLICIT=1; shift 2 ;;
    -k|--keyname)  KEYNAME="${2:?missing value for $1}"; shift 2 ;;
    -p|--project)  PROJECT="${2:?missing value for $1}"; shift 2 ;;
    --author)      AUTHOR="${2:?missing value for $1}"; shift 2 ;;
    --client-id)   CLIENT_ID="${2:?missing value for $1}"; shift 2 ;;
    --ttl)         TTL="${2:?missing value for $1}"; shift 2 ;;
    --opencode)    OPENCODE=1; PERSIST+=("opencode=true"); shift ;;
    --no-opencode) OPENCODE=0; PERSIST+=("opencode=false"); shift ;;
    --copilot)     COPILOT=1; PERSIST+=("copilot=true"); shift ;;
    --no-copilot)  COPILOT=0; PERSIST+=("copilot=false"); shift ;;
    --shell)       SHELL_RC=1; PERSIST+=("shell=true"); shift ;;
    --no-shell)    SHELL_RC=0; PERSIST+=("shell=false"); shift ;;
    --embed-key)   EMBED_KEY=1; EMBED_KEY_EXPLICIT=1; PERSIST+=("embed_key=true"); shift ;;
    --relogin)     RELOGIN=1; shift ;;
    --aliases)     ALIASES=1; PERSIST+=("aliases=true"); shift ;;
    --no-aliases)  ALIASES=0; PERSIST+=("aliases=false"); shift ;;
    -h|--help)     usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage; exit 1 ;;
  esac
done
[[ $EMBED_KEY_EXPLICIT -eq 0 || $OPENCODE -eq 1 ]] || die "--embed-key needs the opencode config; drop --no-opencode"

# The Copilot sync is opt-in, then sticky: without --copilot or --no-copilot
# it runs when the file already holds a provider named "lumen". A file that
# does not parse is not sticky; --copilot reports it instead.
COPILOT_FILE="${COPILOT_HOME:-"${HOME:-}/.copilot"}/providers.json"
if [[ -z "$COPILOT" ]]; then
  COPILOT=0
  if [[ -n "${COPILOT_HOME:-}${HOME:-}" && -f "$COPILOT_FILE" ]] \
      && jq -e 'any(.providers[]?; .name? == "lumen")' "$COPILOT_FILE" >/dev/null 2>&1; then
    COPILOT=1
  fi
fi
if [[ $COPILOT -eq 1 && -z "${COPILOT_HOME:-}${HOME:-}" ]]; then
  die "--copilot needs \$HOME or \$COPILOT_HOME"
fi

# --ttl in seconds, the unit the server takes. The digit limit keeps the
# arithmetic far from overflow; the server enforces its own maximum.
TTL_SECONDS=""
if [[ -n "$TTL" ]]; then
  [[ "$TTL" =~ ^(0|[1-9][0-9]{0,5}([hdw]))$ ]] \
    || die "invalid --ttl: $(sanitize "$TTL") (use 0, or e.g. 12h, 30d, 8w)"
  case "${BASH_REMATCH[2]}" in
    h) TTL_SECONDS=$(( ${TTL%h} * 3600 )) ;;
    d) TTL_SECONDS=$(( ${TTL%d} * 86400 )) ;;
    w) TTL_SECONDS=$(( ${TTL%w} * 604800 )) ;;
    *) TTL_SECONDS=0 ;;
  esac
fi

# With a config sync (opencode or Copilot), a server is named without the
# API's /v1, so that https://host and https://host/v1 (the baseURL form)
# compare equal; the script appends /v1 itself. A run without either sync
# keeps the URL as given (only a trailing / is dropped), so a Lumen mounted
# at a path ending in /v1 still logs in there.
strip_v1() {
  local u="${1%/}"
  [[ $OPENCODE -eq 1 || $COPILOT -eq 1 ]] || { printf '%s' "$u"; return; }
  u="${u%/v1}"
  printf '%s' "${u%/}"
}
SERVER=$(strip_v1 "$SERVER")
command -v curl >/dev/null 2>&1 || die "curl is required"
command -v jq >/dev/null 2>&1 || die "jq is required"

# Only https, except plain http for loopback development servers. Reject
# path traversal: a base URL with .. or empty segments would corrupt the
# endpoints and keys.json host keys built from it. The character whitelist
# keeps anything but a plain host[:port] and path out of the URLs and the
# rc block built from it.
SERVER_RE='^https?://[][A-Za-z0-9.:-]+(/[A-Za-z0-9._~/-]*)?$'
validate_server() {
  local url="$1" scheme hostpath hostport host shown
  shown=$(sanitize "$url")
  [[ "$url" == *"://"* ]] || die "invalid server URL: $shown"
  scheme="${url%%://*}"
  hostpath="${url#*://}"
  hostport="${hostpath%%/*}"
  local path="${hostpath#"$hostport"}"
  case "$scheme" in
    https) : ;;
    http)
      host="${hostport%:*}"
      case "$host" in
        localhost|127.0.0.1|\[::1\]|::1) : ;;
        *) die "refusing plain http for non-local server: $shown (use https)" ;;
      esac
      ;;
    *) die "unsupported URL scheme in: $shown" ;;
  esac
  [[ -n "$hostport" ]] || die "invalid server URL: $shown"
  [[ "$url" =~ $SERVER_RE ]] || die "invalid characters in server URL: $shown"
  [[ "$path" != *".."* ]] || die "server URL path must not contain '..': $shown"
  if [[ "${path%/}" == *//* ]]; then
    die "server URL path must not contain empty segments: $shown"
  fi
}
validate_server "$SERVER"

# Without -s, the server named in the opencode config (CONFIG_URL) must agree
# with $LUMEN_BASE_URL; if that is unset, the config's server is used. -s
# always wins, and the config and rc block are then brought in line with it.
check_opencode_url() {
  [[ $SERVER_EXPLICIT -eq 0 && -n "$CONFIG_URL" ]] || return 0
  if [[ -z "${LUMEN_BASE_URL:-}" ]]; then
    validate_server "$CONFIG_URL"
    SERVER="$CONFIG_URL"
  elif [[ "$CONFIG_URL" != "$SERVER" ]]; then
    die "\$LUMEN_BASE_URL is $(sanitize "$SERVER") but $OPENCODE_FILE uses $(sanitize "$CONFIG_URL"); pass -s URL to choose one"
  fi
}

# Runs once SERVER is final: keys.json entries are keyed by its host.
derive_server_vars() {
  HOST="${SERVER#*://}"
  HOST="${HOST%%/*}"
  LDIR="${LUMEN_CONFIG_DIR:-"$HOME/.config/lumen"}"
  KEYS_JSON="$LDIR/keys.json"
  KEY_PROJECTS_JSON="$LDIR/key_projects.json"
  # One mark per host: a host name (host[:port], see SERVER_RE) holds no /.
  KEYS_PENDING="$LDIR/.keys.pending/$HOST"
}

# keys.json and key_projects.json are a pair: the project recorded for a
# host belongs to the key saved for that host. Both are read and written
# under one lock (a directory, so taking it is atomic), so no run sees one
# file updated without the other. A commit marks its host pending before it
# replaces either file and clears that host's mark once both are in place;
# while a host's mark is there no key is reused for that host, so a commit
# that stopped halfway (a failed rename, a killed run) only costs a new
# login on that host, which writes a fresh pair and clears its mark. The
# marks are per host, so a save for another host never clears one, and
# several hosts can be pending at once.
KEYS_LOCK_HELD=0
lock_keys() {
  local i
  for (( i = 0; i < 100; i++ )); do
    if mkdir "$LDIR/.keys.lock" 2>/dev/null; then
      KEYS_LOCK_HELD=1
      trap 'unlock_keys; exit 1' INT TERM HUP
      return 0
    fi
    sleep 0.1
  done
  die "$LDIR/.keys.lock is held by another lumen.sh run; wait for it to finish. If no lumen.sh is running, remove the lock: an unfinished save is detected and only means a new login"
}
unlock_keys() {
  [[ $KEYS_LOCK_HELD -eq 0 ]] || rmdir "$LDIR/.keys.lock" 2>/dev/null || true
  KEYS_LOCK_HELD=0
  trap - INT TERM HUP
}
# Unlocks before dying, so a failed run never leaves the lock behind.
die_unlocked() { unlock_keys; die "$@"; }

# Snapshots the pair for HOST: SAVED_KEY (keys.json's entry, as stored) and
# RECORD, which is "none" when key_projects.json has no entry for HOST (an
# older install), "match" when the entry is exactly $PROJECT, "other" for
# another project, and "pending" after an unfinished commit. The comparison
# runs in jq on the raw strings. A keys.json that is not one JSON object (a
# blank file holds no keys) or a key_projects.json that is not an object of
# strings stops the run before a login is spent: guessing could send a
# project key where a personal one is meant.
read_key_records() {
  SAVED_KEY=""
  RECORD=none
  [[ -d "$LDIR" ]] || return 0
  lock_keys
  if [[ -f "$KEYS_JSON" ]]; then
    SAVED_KEY=$(jq -r -s --arg h "$HOST" '
      if length == 0 then empty
      elif length == 1 and (.[0] | type) == "object" then .[0][$h] // empty
      else error("invalid") end' "$KEYS_JSON" 2>/dev/null) \
      || die_unlocked "cannot read $KEYS_JSON; fix it, or remove it together with $KEY_PROJECTS_JSON to log in again"
  fi
  if [[ -e "$KEY_PROJECTS_JSON" ]]; then
    RECORD=$(jq -r --arg h "$HOST" --arg p "$PROJECT" '
      if type == "object" and all(.[]; type == "string")
      then (if has($h) | not then "none" elif .[$h] == $p then "match" else "other" end)
      else error("invalid") end' "$KEY_PROJECTS_JSON" 2>/dev/null) || RECORD=""
    # An empty file gives jq no input, so no output and no error.
    case "$RECORD" in
      none|match|other) : ;;
      *) die_unlocked "cannot read $KEY_PROJECTS_JSON; fix it, or remove it together with $KEYS_JSON to log in again" ;;
    esac
  fi
  if [[ -e "$KEYS_PENDING" ]]; then
    RECORD=pending
    echo "An earlier run did not finish saving the key for $HOST; no stored key is reused for it until a new login saves one." >&2
  fi
  unlock_keys
}

# Whether key $1 may be reused for $PROJECT. Without a record for the host
# every key counts as personal. With one, it only describes the saved key:
# an inherited or embedded key that differs from it is never reused.
key_reusable() {
  if [[ $RECORD == pending ]]; then
    return 1
  elif [[ $RECORD == none ]]; then
    [[ -z "$PROJECT" ]]
  else
    [[ $RECORD == match && "$1" == "$SAVED_KEY" ]]
  fi
}

# Prints JSON object file $1 with key $2 set to string $3. A missing or
# blank file counts as {}; anything but one JSON object fails.
json_with() {
  local src="$1"
  [[ -f "$src" ]] || src=/dev/null
  jq -s --arg h "$2" --arg v "$3" '
    if length == 0 then {}
    elif length == 1 and (.[0] | type) == "object" then .[0]
    else error("not one object") end
    | .[$h] = $v' "$src"
}
# Succeeds only if file $1 holds exactly one JSON object.
one_object() { jq -e -s 'length == 1 and (.[0] | type) == "object"' "$1" >/dev/null 2>&1; }

# POSTs form-encoded fields; sets RESP_BODY (body) and RESP_CODE (http code).
http_post() {
  local url="$1" raw
  shift
  local args=()
  local field
  for field in "$@"; do args+=(--data-urlencode "$field"); done
  local out="$TMPDIR_LUMEN/post_headers"
  raw=$(curl -sS --max-time 15 -D "$out" -X POST "$url" "${args[@]}" -w $'\n%{http_code}') || return 1
  RESP_CODE="${raw##*$'\n'}"
  RESP_BODY="${raw%$'\n'*}"
  return 0
}

store_key() {
  # Always store without asking: store_key only runs after a login the user
  # just completed (or a deliberate --relogin), so the freshly issued key is
  # by definition the one they want; prompting could leave a key that the
  # server already revoked kept on disk. The other caller stores a key that
  # was embedded in the opencode config and that the server just accepted.
  mkdir -p "$LDIR"
  chmod 700 "$LDIR"
  # The project the key was issued for ("" for a personal key) goes to
  # key_projects.json, so keys.json stays {host: key}. Both files are staged
  # and checked first; then the commit is marked pending, both are renamed
  # into place with signals deferred, and the mark is cleared (see the
  # comment above lock_keys).
  lock_keys
  local kt pt stopped=0
  kt=$(mktemp "$LDIR/.keys.tmp.XXXXXX")
  pt=$(mktemp "$LDIR/.keys.tmp.XXXXXX")
  trap 'rm -f "$kt" "$pt"; unlock_keys; exit 1' INT TERM HUP
  chmod 600 "$kt" "$pt"
  if ! json_with "$KEYS_JSON" "$HOST" "$1" > "$kt" 2>/dev/null \
      || ! json_with "$KEY_PROJECTS_JSON" "$HOST" "$PROJECT" > "$pt" 2>/dev/null \
      || ! one_object "$kt" || ! one_object "$pt" \
      || ! (umask 077 && mkdir -p "${KEYS_PENDING%/*}" && : > "$KEYS_PENDING"); then
    rm -f "$kt" "$pt"
    die_unlocked "cannot update $KEYS_JSON and $KEY_PROJECTS_JSON, so the new key was not saved; fix them and run lumen.sh --relogin"
  fi
  trap 'stopped=1' INT TERM HUP
  if ! mv "$kt" "$KEYS_JSON" || ! mv "$pt" "$KEY_PROJECTS_JSON" || ! rm -f "$KEYS_PENDING"; then
    rm -f "$kt" "$pt"
    die_unlocked "the new key was not fully saved to $KEYS_JSON and $KEY_PROJECTS_JSON; the next run will not reuse a stored key and logs in again"
  fi
  unlock_keys
  [[ $stopped -eq 0 ]] || exit 1
  record_login "$1" "$SERVER"
}

# $1 holds a key in plaintext: restrict it to the owner, as keys.json is,
# and warn if other users could read it. A missing file is created empty.
# ls -lL works on both GNU and BSD.
restrict_to_owner() {
  if [[ -e "$1" ]]; then
    local mode
    mode=$(ls -lLd "$1")
    if [[ "${mode:4:1}" == r || "${mode:7:1}" == r ]]; then
      echo "warning: $1 was readable by other users; setting it to mode 600" >&2
    fi
  else
    (umask 077 && : > "$1")
  fi
  chmod 600 "$1"
}

# Single-quotes $1 for an rc file so the shell reading it never expands it.
# An embedded ' becomes '\'' (sh, csh) or \' (fish); fish also needs \
# doubled. A character loop avoids ${//} replacement quirks of bash 3.2.
rc_quote() {
  local s="$1" out="" c i
  for (( i = 0; i < ${#s}; i++ )); do
    c="${s:i:1}"
    if [[ "$2" == fish ]]; then
      case "$c" in
        "'") out+="\\'" ;;
        "\\") out+="\\\\" ;;
        *) out+="$c" ;;
      esac
    elif [[ "$c" == "'" ]]; then
      out+="'\\''"
    else
      out+="$c"
    fi
  done
  printf "'%s'" "$out"
}

# Sets the key=value pairs given as arguments in the [lumen] section of
# $LDIR/config.ini (mode 600), the file scripts/claude.sh and examples/rag/rag.py
# read. Every other line (comments, chat_model, embed_model, other sections)
# is kept as it is. The pairs go through the environment so awk does not
# interpret backslashes in them.
write_config_ini() {
  local ini="$LDIR/config.ini" tmp
  mkdir -p "$LDIR"
  chmod 700 "$LDIR"
  restrict_to_owner "$ini"
  tmp=$(mktemp "$LDIR/.config.tmp.XXXXXX")
  # shellcheck disable=SC2016  # awk program, expanded by awk, not the shell
  INI_PAIRS=$(printf '%s\n' "$@") awk '
    BEGIN {
      n = split(ENVIRON["INI_PAIRS"], pair, "\n")
      for (i = 1; i <= n; i++) {
        p = index(pair[i], "=")
        order[i] = substr(pair[i], 1, p - 1); val[order[i]] = substr(pair[i], p + 1)
      }
    }
    # Blank lines are held back so new keys land before them, not after.
    function flush(   i) {
      for (i = 1; i <= n; i++) if (!done[order[i]]) { print order[i] " = " val[order[i]]; done[order[i]] = 1 }
      printf "%s", pend; pend = ""
    }
    /^[ \t]*\[/ {
      if (insec) { flush(); insec = 0 }
      if ($0 ~ /^[ \t]*\[lumen\][ \t]*$/) { insec = 1; seen = 1 }
      print; next
    }
    insec && /^[ \t]*$/ { pend = pend $0 "\n"; next }
    insec && match($0, /^[ \t]*[A-Za-z_]+[ \t]*[=:]/) {
      k = substr($0, 1, RLENGTH - 1); gsub(/^[ \t]+|[ \t]+$/, "", k)
      if (k in val) {
        printf "%s", pend; pend = ""
        print k " = " val[k]; done[k] = 1; next
      }
    }
    { if (insec) { printf "%s", pend; pend = "" } print }
    END {
      if (insec) flush()
      else if (!seen) { if (NR > 0) print ""; print "[lumen]"; flush() }
    }
  ' "$ini" > "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$ini"
}

# Remembers the options given on the command line as the next run's defaults.
persist_options() {
  [[ ${#PERSIST[@]} -eq 0 ]] || write_config_ini "${PERSIST[@]}"
}

# Records a login: config.ini always, the shell rc file unless --no-shell.
record_login() {
  write_config_ini "base_url=$2" "api_key=$1"
  [[ $SHELL_RC -eq 0 ]] || install_rc_key "$1" "$2"
}

install_rc_key() {
  local shell rc tmp key url
  shell=$(basename "${SHELL:-}")
  key=$(rc_quote "$1" "$shell")
  url=$(rc_quote "$2" "$shell")
  local -a lines
  case "$shell" in
    bash)
      rc="$HOME/.bashrc"
      lines=("export LUMEN_API_KEY=$key" "export LUMEN_BASE_URL=$url")
      ;;
    zsh)
      rc="$HOME/.zshrc"
      lines=("export LUMEN_API_KEY=$key" "export LUMEN_BASE_URL=$url")
      ;;
    csh|tcsh)
      rc="$HOME/.cshrc"
      lines=("setenv LUMEN_API_KEY $key" "setenv LUMEN_BASE_URL $url")
      ;;
    fish)
      rc="$HOME/.config/fish/config.fish"
      lines=("set -gx LUMEN_API_KEY $key" "set -gx LUMEN_BASE_URL $url")
      ;;
    *)
      echo "unknown shell '$shell': key stored in $KEYS_JSON only" >&2
      return 0
      ;;
  esac
  tmp=$(mktemp)
  if [[ -f "$rc" ]]; then
    awk -v b="$RC_BLOCK_BEGIN" -v e="$RC_BLOCK_END" '$0==b{s=1;next} $0==e{s=0;next} !s{print}' "$rc" > "$tmp"
  fi
  {
    printf '%s\n' "$RC_BLOCK_BEGIN"
    printf '%s\n' "${lines[@]}"
    printf '%s\n' "$RC_BLOCK_END"
  } >> "$tmp"
  # Restrict before writing: the rc file now holds the key.
  restrict_to_owner "$rc"
  cat "$tmp" > "$rc"
  rm -f "$tmp"
}

# Prints $1 if it is a plain positive integer, else the default $2. Server
# values reach $(( )), which would evaluate expressions (and command
# substitutions in array subscripts) hidden in them. An optional $3 caps the
# result, so the server cannot make the client wait arbitrarily long.
positive_int() {
  local v="$2"
  [[ "$1" =~ ^[1-9][0-9]{0,8}$ ]] && v="$1"
  if [[ -n "${3:-}" ]] && (( v > $3 )); then v="$3"; fi
  printf '%s' "$v"
}

MAX_INTERVAL=60
MAX_EXPIRES_IN=1800
MAX_RETRY_AFTER=60

device_login() {
  local interval expires_in deadline approved_by
  local -a fields=("client_id=$CLIENT_ID" "name=$KEYNAME" "author=$AUTHOR")
  [[ -z "$TTL_SECONDS" ]] || fields+=("ttl=$TTL_SECONDS")
  [[ -z "$PROJECT" ]] || fields+=("project=$PROJECT")
  if ! http_post "$SERVER/oauth/device_authorization" "${fields[@]}"; then
    die "cannot reach $SERVER"
  fi
  if [[ "$RESP_CODE" != "200" ]]; then
    die "login request rejected ($RESP_CODE): $(sanitize "$(jq -r '.error_description // .error // "unknown error"' <<<"$RESP_BODY" 2>/dev/null || echo "$RESP_BODY")")"
  fi
  local device_code user_code
  device_code=$(jq -r .device_code <<<"$RESP_BODY")
  user_code=$(sanitize "$(jq -r .user_code <<<"$RESP_BODY")")
  interval=$(positive_int "$(jq -r '.interval // 5' <<<"$RESP_BODY")" 5 "$MAX_INTERVAL")
  expires_in=$(positive_int "$(jq -r '.expires_in // 600' <<<"$RESP_BODY")" 600 "$MAX_EXPIRES_IN")
  if [[ -n "$PROJECT" ]]; then
    echo "To authorize '$KEYNAME' for $CLIENT_ID for project $(sanitize "$PROJECT"):"
  else
    echo "To authorize '$KEYNAME' for $CLIENT_ID:"
  fi
  echo "  1. open $(sanitize "$(jq -r .verification_uri <<<"$RESP_BODY")")"
  echo "  2. enter code $user_code"
  local vfull
  vfull=$(sanitize "$(jq -r '.verification_uri_complete // empty' <<<"$RESP_BODY")")
  # Only open links on the server itself, never another scheme or host.
  if [[ "$vfull" == "$SERVER/"* ]]; then
    if command -v open >/dev/null 2>&1; then open "$vfull" >/dev/null 2>&1 || true
    elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$vfull" >/dev/null 2>&1 || true
    fi
  fi
  deadline=$(( $(date +%s) + expires_in ))
  while :; do
    sleep "$interval"
    (( $(date +%s) >= deadline )) && die "timed out waiting for authorization"
    if ! http_post "$SERVER/oauth/token" \
        "grant_type=urn:ietf:params:oauth:grant-type:device_code" \
        "device_code=$device_code" "client_id=$CLIENT_ID"; then
      continue  # transient network failure; keep polling until the deadline
    fi
    if [[ "$RESP_CODE" == "200" ]]; then
      local key
      key=$(jq -r '.access_token // empty' <<<"$RESP_BODY")
      [[ "$key" =~ $KEY_RE ]] || die "unexpected token response"
      approved_by=$(sanitize "$(jq -r '.approved_by // "an account"' <<<"$RESP_BODY")")
      echo "Approved by $approved_by."
      # Older servers send no expires_at; null means the key never expires.
      local expires
      expires=$(sanitize "$(jq -r 'if has("expires_at") then (.expires_at // "never") else empty end' <<<"$RESP_BODY")")
      if [[ "$expires" == never ]]; then
        echo "The key never expires."
      elif [[ -n "$expires" ]]; then
        echo "The key expires at $expires."
      fi
      store_key "$key"
      export LUMEN_API_KEY="$key"
      return 0
    fi
    local error
    error=$(jq -r '.error // empty' <<<"$RESP_BODY" 2>/dev/null || true)
    case "$error" in
      authorization_pending) sleep 0 ;;
      slow_down)
        interval=$((interval + 5))
        (( interval > MAX_INTERVAL )) && interval=$MAX_INTERVAL
        sleep "$interval"
        ;;
      access_denied)
        local reason
        reason=$(sanitize "$(jq -r '.error_description // empty | strings' <<<"$RESP_BODY" 2>/dev/null || true)")
        die "authorization denied${reason:+: $reason}"
        ;;
      expired_token) die "authorization expired" ;;
      invalid_grant) die "authorization request is no longer valid" ;;
      *)
        if [[ "$RESP_CODE" == "429" ]]; then
          local ra
          ra=$(awk 'tolower($1)=="retry-after:"{gsub(/\r/,"",$2); print $2}' "$TMPDIR_LUMEN/post_headers" 2>/dev/null || true)
          sleep "$(positive_int "$ra" $((interval + 5)) "$MAX_RETRY_AFTER")"
        else
          sleep "$interval"
        fi
        ;;
    esac
  done
}

resolve_key() {
  # An inherited key belongs to the server that issued it; keys exported by a
  # previous login set LUMEN_BASE_URL alongside the key. The :- fallback keeps
  # hand-exported keys (no LUMEN_BASE_URL) working against the default server,
  # and strip_v1 matches hand-set values that carry a trailing slash (or, with
  # the opencode config, /v1) the same way SERVER was stripped.
  local want
  want=$(strip_v1 "${LUMEN_BASE_URL:-$DEFAULT_SERVER}")
  KEY_SOURCE=""
  # A stored, inherited or embedded key is reused only when it was issued for
  # the requested project ("" means personal); see key_reusable.
  local skipped=0
  read_key_records
  if [[ $RELOGIN -eq 0 && -n "${LUMEN_API_KEY:-}" \
        && "$want" == "$SERVER" ]]; then
    if [[ ! "$LUMEN_API_KEY" =~ $KEY_RE ]]; then
      echo "warning: ignoring malformed LUMEN_API_KEY (unset it or run lumen.sh --relogin)" >&2
    elif key_reusable "$LUMEN_API_KEY"; then
      KEY_SOURCE="env"
    else
      skipped=1
    fi
  fi
  if [[ -z "$KEY_SOURCE" && $RELOGIN -eq 0 && -n "$SAVED_KEY" ]]; then
    if [[ ! "$SAVED_KEY" =~ $KEY_RE ]]; then
      echo "warning: ignoring malformed key for $HOST in $KEYS_JSON (run lumen.sh --relogin to replace it)" >&2
    elif key_reusable "$SAVED_KEY"; then
      export LUMEN_API_KEY="$SAVED_KEY"
      KEY_SOURCE=keys
    else
      skipped=1
    fi
  fi
  # The embedded key and the config's baseURL are a pair: the key only
  # counts for the server the config names, so it is never sent elsewhere.
  local embedded=""
  [[ "$CONFIG_URL" != "$SERVER" ]] || embedded="$CONFIG_KEY"
  if [[ -n "$KEY_SOURCE" ]]; then
    if [[ $SERVER_EXPLICIT -eq 0 && -n "$embedded" && "$embedded" != "$LUMEN_API_KEY" ]]; then
      local src="the key for $HOST in $KEYS_JSON"
      [[ $KEY_SOURCE != env ]] || src="\$LUMEN_API_KEY"
      die "the key in $OPENCODE_FILE differs from $src; run lumen.sh --relogin to replace both with a new key, or pass -s $(sanitize "$SERVER") to keep $src"
    fi
    return 0
  fi
  if [[ $RELOGIN -eq 0 && -n "$embedded" ]]; then
    if key_reusable "$embedded"; then
      export LUMEN_API_KEY="$embedded"
      KEY_SOURCE=config
      return 0
    fi
    skipped=1
  fi
  if [[ $skipped -eq 1 ]]; then
    if [[ -n "$PROJECT" ]]; then
      echo "No key for project $(sanitize "$PROJECT") is stored for $HOST; requesting one." >&2
    else
      echo "No personal key is stored for $HOST; requesting one." >&2
    fi
  fi
  device_login
  KEY_SOURCE=login
}

# Sets CONFIG_URL (the config's baseURL without /v1, so it compares with
# SERVER) and CONFIG_KEY (its literal apiKey, empty for {env:...}).
read_opencode_config() {
  local json
  json=$(jsonc_to_json "$OPENCODE_FILE" | jq -c '.provider.lumen.options // {}') \
    || die "cannot parse $OPENCODE_FILE"
  CONFIG_URL=$(strip_v1 "$(jq -r '.baseURL // empty | strings' <<<"$json")")
  CONFIG_KEY=$(jq -r '.apiKey // empty | strings' <<<"$json")
  [[ "$CONFIG_KEY" =~ $KEY_RE ]] || CONFIG_KEY=""
}

# Sets OPENCODE_FILE to the opencode config to update: $OPENCODE_CONFIG,
# else opencode.json (it wins when both exist), else opencode.jsonc. A
# missing file is created, owner-only, with just the schema line.
resolve_opencode_config() {
  local dir="$HOME/.config/opencode"
  if [[ -n "${OPENCODE_CONFIG:-}" ]]; then
    OPENCODE_FILE="$OPENCODE_CONFIG"
  elif [[ -f "$dir/opencode.json" ]]; then
    OPENCODE_FILE="$dir/opencode.json"
  else
    OPENCODE_FILE="$dir/opencode.jsonc"
  fi
  if [[ ! -f "$OPENCODE_FILE" ]]; then
    mkdir -p "$(dirname "$OPENCODE_FILE")"
    # shellcheck disable=SC2016  # "$schema" is a literal JSON key
    (umask 077 && printf '{"$schema": "https://opencode.ai/config.json"}\n' > "$OPENCODE_FILE")
    echo "Created $OPENCODE_FILE"
  fi
}

# JSONC -> JSON for jq: drops // and /* */ comments and trailing commas
# before } or ], but never inside strings (so "https://..." survives). With
# check=1 it prints nothing and exits 0 only if the input has comments.
# shellcheck disable=SC2016  # awk program, expanded by awk, not the shell
JSONC_AWK='
  function out(s) { if (!check) printf "%s", s }
  {
    line = $0 "\n"; n = length(line)
    for (i = 1; i <= n; i++) {
      c = substr(line, i, 1)
      if (blk) { if (c == "*" && substr(line, i + 1, 1) == "/") { blk = 0; i++ }; continue }
      if (str) {
        out(c)
        if (esc) esc = 0
        else if (c == "\\") esc = 1
        else if (c == "\"") str = 0
        continue
      }
      if (c == "/" && substr(line, i + 1, 1) == "/") { found = 1; if (check) exit; i = n - 1; continue }
      if (c == "/" && substr(line, i + 1, 1) == "*") { found = 1; if (check) exit; blk = 1; i++; continue }
      if (pend != "") {
        if (c ~ /[ \t\r\n]/) { pend = pend c; continue }
        if (c == "}" || c == "]") pend = substr(pend, 2)
        out(pend); pend = ""
      }
      if (c == ",") { pend = c; continue }
      if (c == "\"") str = 1
      out(c)
    }
  }
  END { if (check) exit !found; out(pend) }
'
jsonc_to_json() { awk -v check=0 "$JSONC_AWK" "$1"; }
jsonc_has_comments() { awk -v check=1 "$JSONC_AWK" "$1"; }

# Sets MODELS_JSON to the /v1/models response, fetched once per run and
# shared by both syncs; any failure stops the run before a file is written.
fetch_models() {
  local code
  if ! MODELS_JSON=$(curl -sS -H "Authorization: Bearer $LUMEN_API_KEY" -w $'\n%{http_code}' "$SERVER/v1/models"); then
    die "failed to fetch $SERVER/v1/models — check the key with: lumen.sh --relogin"
  fi
  code="${MODELS_JSON##*$'\n'}"
  MODELS_JSON="${MODELS_JSON%$'\n'*}"
  [[ "$code" != "401" ]] || die "key expired or revoked — run lumen.sh --relogin"
  if [[ "$code" != 2?? ]]; then
    die "failed to fetch $SERVER/v1/models ($code) — check the key with: lumen.sh --relogin"
  fi
}

sync_models() {
  local config="$OPENCODE_FILE"
  local models_json="$MODELS_JSON"

  local new_models model_count old_models added removed tmp
  local skip_aliases_json="false"
  [[ $ALIASES -eq 0 ]] && skip_aliases_json="true"
  new_models=$(printf '%s' "$models_json" | jq --argjson skip_aliases "$skip_aliases_json" '
    [.data[]
     | select(($skip_aliases | not) or (.parent == null))
     # OpenCode chats in text, so skip models that take no text input (e.g. audio-only); unknown modalities are kept.
     | select(((.input_modalities // []) | length) == 0 or ((.input_modalities | index("text")) != null))
     # Embedding models (output_modalities ["embedding"]) cannot chat; they are called through /v1/embeddings.
     # Only an array can hold the marker; any other value (a stored scalar) is not one.
     | select(((.output_modalities | type) != "array") or ((.output_modalities | index("embedding")) == null))
     # Decision models (output_modalities ["decision"]) cannot chat either; they are called through /v1/systemone or /v1/decisions.
     | select(((.output_modalities | type) != "array") or ((.output_modalities | index("decision")) == null))
     | {
       key: .id,
       value: (
         {name: (.id + " via Lumen" + (if .parent then " (alias of " + .parent + ")" else "" end))}
         + {limit: (({context: .max_model_len} + (if .max_output_tokens then {output: .max_output_tokens} else {} end)))}
         # OpenCode prices cached input and cache writes separately and would
         # charge nothing for them without a rate, so state both: a cache read
         # costs the cached-input rate when the model has one, else the ordinary
         # input rate; a cache write costs the cache-write rate when set, else
         # 0 (how Lumen bills an unset write rate).
         + {cost: {input: .input_cost_per_million, output: .output_cost_per_million,
                   cache: {read: (.cached_input_cost_per_million // .input_cost_per_million),
                           write: (.cache_write_cost_per_million // 0)}}}
         # Capability flags (issue #79): OpenCode derives image support from
         # modalities.input, not from attachment, and spells the function-call
         # flag tool_call. Unknown fields stay omitted, except tool_call:
         # OpenCode assumes tool calling unless the config says false, so it
         # is always written.
         + (if ((.input_modalities // []) | length) > 0 or ((.output_modalities // []) | length) > 0
            then {modalities: (
              (if ((.input_modalities // []) | length) > 0 then {input: .input_modalities} else {} end)
              + (if ((.output_modalities // []) | length) > 0 then {output: .output_modalities} else {} end)
            )}
            else {} end)
         + (if ((.input_modalities // []) | index("image")) != null then {attachment: true} else {} end)
         + {tool_call: (.supports_function_calling == true)}
         + (if .supports_reasoning == true then {reasoning: true} else {} end)
       )
     }] | from_entries')

  model_count=$(printf '%s' "$new_models" | jq 'length')
  if [[ "$model_count" -eq 0 ]]; then
    die "Lumen returned no models; leaving $config untouched"
  fi

  old_models=$(jsonc_to_json "$config" | jq '.provider.lumen.models // {}')

  added=$(comm -23 <(jq -r 'keys[]' <<<"$new_models") <(jq -r 'keys[]' <<<"$old_models"))
  removed=$(comm -13 <(jq -r 'keys[]' <<<"$new_models") <(jq -r 'keys[]' <<<"$old_models"))

  # Embedding is sticky: a config that already holds a literal key gets the
  # current one written back, so it never keeps a stale key. Only
  # --embed-key turns {env:LUMEN_API_KEY} into a literal key. A backup of
  # the config may hold an earlier key, so it is restricted as well.
  local embed=false old_key
  old_key=$(jsonc_to_json "$config" | jq -r '.provider.lumen.options.apiKey // empty | strings' 2>/dev/null || true)
  if [[ $EMBED_KEY -eq 1 || "$old_key" =~ $KEY_RE ]]; then
    embed=true
    restrict_to_owner "$config"
    [[ ! -e "$config.bak" ]] || restrict_to_owner "$config.bak"
  fi

  # The rewrite is plain JSON, so comments are lost: keep the original once.
  # The copy is created owner-only, as it may hold a key.
  if jsonc_has_comments "$config"; then
    if [[ -e "$config.bak" ]]; then
      echo "warning: comments in $config are not kept when it is rewritten (an earlier copy is in $config.bak)" >&2
    else
      (umask 077 && cp "$config" "$config.bak")
      echo "warning: comments in $config are not kept when it is rewritten; the original is saved as $config.bak" >&2
    fi
  fi

  tmp=$(mktemp "$config.tmp.XXXXXX")
  trap 'rm -f "$tmp"' EXIT

  jsonc_to_json "$config" | jq --argjson models "$new_models" --arg base "$SERVER" \
      --argjson embed "$embed" '
    (if .provider and .provider.lumen then .provider.lumen else null end) as $lumen
    | .provider = ((.provider // {}) + {lumen: (
        if $lumen then
          $lumen + {models: $models}
          | .options = ((.options // {}) + {baseURL: ($base + "/v1")})
          | if $embed then .options = ((.options // {}) + {apiKey: env.LUMEN_API_KEY}) else . end
        else
          {
            npm: "@ai-sdk/openai-compatible",
            name: "Lumen",
            options: {
              baseURL: ($base + "/v1"),
              apiKey: (if $embed then env.LUMEN_API_KEY else "{env:LUMEN_API_KEY}" end)
            },
            models: $models
          }
        end
      )})
    | if ((.enabled_providers // []) | index("lumen")) == null
      then .enabled_providers = ((.enabled_providers // []) + ["lumen"])
      else .
      end
  ' > "$tmp"
  mv "$tmp" "$config"
  trap 'rm -rf "$TMPDIR_LUMEN"' EXIT

  if [[ -n "$removed" ]]; then
    echo "Removed models:"
    printf '%s\n' "$removed" | sed 's/^/  - /'
  fi
  if [[ -n "$added" ]]; then
    echo "Added models:"
    printf '%s\n' "$added" | sed 's/^/  + /'
  fi
  echo "Updated $model_count models in $config"
  [[ "$embed" == false ]] || echo "The key is embedded in $config"
}

# Writes the "lumen" provider and its models into the Copilot CLI's
# providers.json, the same mapping /connect uses (plus aliases): the lumen
# provider and every model with provider "lumen" are replaced, everything
# else in the file is kept. Copilot reads no environment reference for the
# key, so the literal key is written and the file is owner-only. The file
# always follows this run's server and key.
sync_copilot() {
  local config="$COPILOT_FILE"
  local skip_aliases_json="false"
  [[ $ALIASES -eq 0 ]] && skip_aliases_json="true"

  local new_models model_count
  new_models=$(printf '%s' "$MODELS_JSON" | jq --argjson skip_aliases "$skip_aliases_json" '
    [.data[]
     | select(($skip_aliases | not) or (.parent == null))
     # Copilot chats in text: skip models without text input (as for OpenCode).
     | select(((.input_modalities // []) | length) == 0 or ((.input_modalities | index("text")) != null))
     # Embedding and decision models cannot chat; they are called through /v1/embeddings, /v1/systemone or /v1/decisions.
     | select(((.output_modalities | type) != "array") or ((.output_modalities | index("embedding")) == null and (.output_modalities | index("decision")) == null))
     | ((.max_model_len // 0) > 0) as $ctx
     | ((.max_output_tokens // 0) > 0) as $out
     | {id: .id, provider: "lumen",
        name: (.id + " via Lumen" + (if .parent then " (alias of " + .parent + ")" else "" end))}
       + (if $ctx and $out then {maxPromptTokens: (.max_model_len - .max_output_tokens),
                                 maxContextWindowTokens: .max_model_len,
                                 maxOutputTokens: .max_output_tokens}
          # Without a known output cap the whole window is available to the prompt.
          elif $ctx then {maxPromptTokens: .max_model_len, maxContextWindowTokens: .max_model_len}
          elif $out then {maxOutputTokens: .max_output_tokens}
          else {} end)
       # Lumen stores no per-model effort levels yet: reasoning models get the
       # default three.
       + {capabilities: {supports: (
           {vision: (((.input_modalities // []) | index("image")) != null),
            toolCalls: (.supports_function_calling == true)}
           + (if .supports_reasoning == true
              then {thinking: true, reasoning_effort: ["low", "medium", "high"]}
              else {} end))}}
    ]')

  model_count=$(jq 'length' <<<"$new_models")
  if [[ "$model_count" -eq 0 ]]; then
    die "Lumen returned no models; leaving $config untouched"
  fi

  # Only the shape this script can merge without losing anything: an object
  # whose providers and models, when present, are arrays. Anything else is
  # reported before the file or its mode is touched.
  local current="{}" created=0
  if [[ -s "$config" ]]; then
    current=$(jq -c '
      if type == "object"
         and ((.providers | type) as $t | $t == "array" or $t == "null")
         and ((.models | type) as $t | $t == "array" or $t == "null")
      then . else error("unsupported shape") end' "$config" 2>/dev/null) \
      || die "cannot parse $config (expected an object with providers and models arrays); leaving it untouched"
  fi

  local added removed tmp
  added=$(comm -23 <(jq -r '.[].id' <<<"$new_models" | sort) \
                   <(jq -r '.models[]? | select(.provider? == "lumen") | .id' <<<"$current" | sort))
  removed=$(comm -13 <(jq -r '.[].id' <<<"$new_models" | sort) \
                     <(jq -r '.models[]? | select(.provider? == "lumen") | .id' <<<"$current" | sort))

  if [[ -e "$config" ]]; then
    restrict_to_owner "$config"
  else
    mkdir -p "$(dirname "$config")"
    created=1
  fi

  tmp=$(mktemp "$config.tmp.XXXXXX")
  trap 'rm -f "$tmp"' EXIT
  # The key is read from the environment, not passed as an argument, so it
  # never shows in the process list.
  jq --argjson models "$new_models" --arg base "$SERVER" '
    # Only the lumen provider and lumen models are replaced; every other
    # entry, including ones that are not objects, is kept as it is.
    def other(f): select(type != "object" or (f != "lumen"));
    .providers = ([(.providers // [])[] | other(.name)]
                  + [{name: "lumen", type: "openai", baseUrl: ($base + "/v1"),
                      wireApi: "completions", apiKey: env.LUMEN_API_KEY}])
    | .models = ([(.models // [])[] | other(.provider)] + $models)
  ' <<<"$current" > "$tmp" || die "cannot update $config"
  chmod 600 "$tmp"
  mv "$tmp" "$config"
  trap 'rm -rf "$TMPDIR_LUMEN"' EXIT
  [[ $created -eq 0 ]] || echo "Created $config"

  if [[ -n "$removed" ]]; then
    echo "Removed models:"
    printf '%s\n' "$removed" | sed 's/^/  - /'
  fi
  if [[ -n "$added" ]]; then
    echo "Added models:"
    printf '%s\n' "$added" | sed 's/^/  + /'
  fi
  echo "Updated $model_count models in $config"
  echo "The key is embedded in $config"
}

TMPDIR_LUMEN=$(mktemp -d)
trap 'rm -rf "$TMPDIR_LUMEN"' EXIT

# A --no-opencode run never reads the config, so it chooses the server and
# key exactly as before.
CONFIG_URL=""
CONFIG_KEY=""
OPENCODE_FILE=""
if [[ $OPENCODE -eq 1 ]]; then
  resolve_opencode_config
  read_opencode_config
  check_opencode_url
fi
derive_server_vars

resolve_key

if [[ $OPENCODE -eq 0 && $COPILOT -eq 0 ]]; then
  persist_options
  echo "LUMEN_API_KEY=$LUMEN_API_KEY"
  exit 0
fi

fetch_models
[[ $OPENCODE -eq 0 ]] || sync_models
[[ $COPILOT -eq 0 ]] || sync_copilot

# Only now that the server accepted the key: a key taken from the config
# joins keys.json and the rc block, and with -s the rc block follows the
# chosen server, so it never pairs one server's URL with another's key. An
# env or keys.json key is deliberately not (re)written to keys.json.
case "$KEY_SOURCE" in
  config) store_key "$LUMEN_API_KEY" ;;
  env|keys) [[ $SERVER_EXPLICIT -eq 0 ]] || record_login "$LUMEN_API_KEY" "$SERVER" ;;
esac
persist_options
