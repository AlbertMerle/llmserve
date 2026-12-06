#!/usr/bin/env bash
# Shared helpers for llmserve. Sourced by bin/llmserve — do not execute directly.
#
# Compatibility target: Bash 4+ on Linux (Arch). Avoids fragile GNU-only
# assumptions where a portable fallback is cheap.

# Only force nounset/pipefail when we own the shell options (not if already set by caller).
set -euo pipefail

# Preserve ROOT if the caller already resolved it (e.g. via symlink walk).
_llmserve_root() {
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  printf '%s' "$here"
}
ROOT="${LLMSERVE_ROOT:-${ROOT:-$(_llmserve_root)}}"

# shellcheck source=/dev/null
source "$ROOT/config.env"

# Expand MODELS_DIR if it still contains an unset-style relative path quirk
MODELS_DIR="${MODELS_DIR:-$ROOT/models}"
STATE_DIR="${STATE_DIR:-$ROOT/state}"
LOG_DIR="${LOG_DIR:-$ROOT/logs}"
PID_FILE="${PID_FILE:-$STATE_DIR/llama-server.pid}"
MODEL_FILE="${MODEL_FILE:-$STATE_DIR/current-model}"
API_KEY_FILE="${API_KEY_FILE:-$STATE_DIR/api.key}"
COMPUTE_FILE="${COMPUTE_FILE:-$STATE_DIR/compute-mode}"
LLAMA_BIN_FILE="${LLAMA_BIN_FILE:-$STATE_DIR/llama-bin}"
LOG_FILE="${LOG_FILE:-$LOG_DIR/llama-server.log}"
LOCK_FILE="${LOCK_FILE:-$STATE_DIR/llmserve.lock}"
MODELS_CONF="${MODELS_CONF:-$ROOT/models.conf}"
MONITOR_PY="${MONITOR_PY:-$ROOT/lib/monitor.py}"

# Voice (Whisper + Piper) — sourced after paths so STATE_DIR/LOG_DIR exist
# shellcheck source=/dev/null
source "$ROOT/lib/voice.sh"

# Secrets and runtime state: owner-only. Models/logs stay group-readable by default.
mkdir -p "$MODELS_DIR" "$LOG_DIR"
mkdir -p -m 700 "$STATE_DIR"
chmod 700 "$STATE_DIR" 2>/dev/null || true

die()  { printf 'llmserve: %s\n' "$*" >&2; exit 1; }
info() { printf 'llmserve: %s\n' "$*"; }
warn() { printf 'llmserve: warning: %s\n' "$*" >&2; }

have() { command -v "$1" >/dev/null 2>&1; }

# Resolve LLAMA_CMD (array): state/llama-bin override, LLAMA_SERVER_BIN, or PATH fallback.
resolve_llama_cmd() {
  local override=""
  LLAMA_CMD=()
  if [[ -f "${LLAMA_BIN_FILE:-}" ]]; then
    override="$(trim "$(tr -d '\n\r' <"$LLAMA_BIN_FILE" 2>/dev/null || true)")"
  fi
  if [[ -n "$override" ]]; then
    read -ra LLAMA_CMD <<<"$override"
  elif [[ -n "${LLAMA_SERVER_BIN:-}" ]]; then
    read -ra LLAMA_CMD <<<"$LLAMA_SERVER_BIN"
    if ! have "${LLAMA_CMD[0]}" && [[ ! -x "${LLAMA_CMD[0]}" ]]; then
      if have llama; then
        LLAMA_CMD=(llama server)
      elif have llama-server; then
        LLAMA_CMD=(llama-server)
      fi
    fi
  elif have llama; then
    LLAMA_CMD=(llama server)
  else
    LLAMA_CMD=(llama-server)
  fi
  export LLAMA_SERVER_BIN="${LLAMA_CMD[*]}"
}
llama_available() {
  resolve_llama_cmd
  have "${LLAMA_CMD[0]}" || [[ -x "${LLAMA_CMD[0]}" ]]
}
# True if pid is a llama.cpp server: argv0/exe named llama-server or llama
# (new CLI: `llama server`), or "llama-server"/"llama server" in its cmdline.
pid_is_llama() {
  local pid="$1" a0 exe cmdline
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  if [[ -r "/proc/$pid/cmdline" ]]; then
    cmdline="$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)"
    a0="${cmdline%% *}"
    a0="${a0##*/}"
    [[ "$a0" == llama-server || "$a0" == llama ]] && return 0
    grep -Eq 'llama[- ]server' <<<"$cmdline" && return 0
  fi
  if [[ -L "/proc/$pid/exe" ]]; then
    exe="$(readlink -f "/proc/$pid/exe" 2>/dev/null || true)"
    exe="${exe##*/}"
    [[ "$exe" == llama-server || "$exe" == llama ]] && return 0
  fi
  return 1
}
llama_cmd_display() { resolve_llama_cmd; printf '%s' "${LLAMA_CMD[*]}"; }

# Trim leading/trailing IFS whitespace without xargs (xargs is unsafe for -flags / quotes).
trim() {
  local s="${1-}"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

require_bash4() {
  if (( BASH_VERSINFO[0] < 4 )); then
    die "bash 4+ required (found $BASH_VERSION)"
  fi
}

validate_config() {
  local port
  port="$(trim "${PORT:-}")"
  [[ "$port" =~ ^[0-9]+$ ]] || die "PORT must be an integer (got: ${PORT:-empty})"
  (( port >= 1 && port <= 65535 )) || die "PORT out of range 1..65535 (got: $port)"
  PORT="$port"

  CTX_SIZE="$(trim "${CTX_SIZE:-8192}")"
  [[ "$CTX_SIZE" =~ ^[0-9]+$ ]] || die "CTX_SIZE must be an integer"

  THREADS="$(trim "${THREADS:--1}")"
  [[ "$THREADS" =~ ^-?[0-9]+$ ]] || die "THREADS must be an integer"

  STOP_TIMEOUT="$(trim "${STOP_TIMEOUT:-20}")"
  START_TIMEOUT="$(trim "${START_TIMEOUT:-120}")"
  [[ "$STOP_TIMEOUT" =~ ^[0-9]+$ && "$START_TIMEOUT" =~ ^[0-9]+$ ]] || die "timeouts must be integers"

  HOST="$(trim "${HOST:-127.0.0.1}")"
  [[ -n "$HOST" ]] || die "HOST must not be empty"
}

# True if path is a usable model file (regular file or symlink → regular file, non-empty).
usable_model_file() {
  local f="$1"
  [[ -e "$f" && -f "$f" && -r "$f" && -s "$f" ]]
}

# Current API key (empty string = auth disabled / no key required).
api_key() {
  if [[ ! -f "$API_KEY_FILE" ]]; then
    printf ''
    return 0
  fi
  trim "$(tr -d '\n\r' <"$API_KEY_FILE")"
}

auth_enabled() {
  [[ -n "$(api_key)" ]]
}

# Display form for menus: blank shows as "" so you know where to type.
api_key_display() {
  local k
  k="$(api_key)"
  if [[ -z "$k" ]]; then
    printf '""'
  else
    printf '"%s"' "$k"
  fi
}

# Masked preview for logs (never print full key in doctor/status unless asked).
api_key_preview() {
  local k
  k="$(api_key)"
  if [[ -z "$k" ]]; then
    printf '"" (no auth)'
    return 0
  fi
  if (( ${#k} <= 8 )); then
    printf '"********"'
  else
    printf '"%s…%s"' "${k:0:4}" "${k: -4}"
  fi
}

# Set or clear API key. Empty => no auth required.
# llama-server only reads the key at startup — restart if the server is ON.
set_api_key() {
  local new="${1-}"
  new="${new//$'\r'/}"
  new="${new//$'\n'/}"
  # Keep intentional internal spaces? No — keys should be a single token.
  new="$(trim "$new")"

  if [[ -n "$new" && "$new" =~ [[:space:]] ]]; then
    warn "API key must not contain spaces"
    return 1
  fi

  umask 077
  if [[ -z "$new" ]]; then
    printf '' | atomic_write "$API_KEY_FILE"
    chmod 600 "$API_KEY_FILE"
    info "API key cleared — auth OFF (clients need no key)"
  else
    printf '%s\n' "$new" | atomic_write "$API_KEY_FILE"
    chmod 600 "$API_KEY_FILE"
    info "API key set — auth ON (Bearer token required)"
    info "value: $(api_key_display)"
  fi
  return 0
}

# Back-compat no-op name used by older call sites.
ensure_api_key() {
  # Ensure the file exists (blank by default) so --api-key-file paths are stable when set later.
  if [[ ! -f "$API_KEY_FILE" ]]; then
    umask 077
    printf '' | atomic_write "$API_KEY_FILE"
    chmod 600 "$API_KEY_FILE"
  fi
}

# Compute device for llama-server: cpu | gpu
# cpu → --n-gpu-layers 0 (weights in DRAM, CPU inference)
# gpu → use N_GPU_LAYERS from config.env (VRAM / GPU)
compute_mode() {
  local m
  if [[ -f "$COMPUTE_FILE" ]]; then
    m="$(trim "$(tr -d '\n\r' <"$COMPUTE_FILE")")"
    m="${m,,}"
  else
    m=""
  fi
  case "$m" in
    cpu|gpu) printf '%s' "$m" ;;
    *) printf 'gpu' ;;  # default: GPU-focused when available
  esac
}

compute_mode_display() {
  local m layers
  m="$(compute_mode)"
  if [[ "$m" == "cpu" ]]; then
    printf 'cpu (DRAM · n-gpu-layers 0)'
  else
    layers="$(trim "${N_GPU_LAYERS:-auto}")"
    printf 'gpu (VRAM · n-gpu-layers %s)' "$layers"
  fi
}

# Effective --n-gpu-layers value for the current compute mode.
effective_n_gpu_layers() {
  if [[ "$(compute_mode)" == "cpu" ]]; then
    printf '0'
  else
    printf '%s' "$(trim "${N_GPU_LAYERS:-auto}")"
  fi
}

# Set compute mode. Prints Restart Required if llama-server is running.
# Returns 0 on success, 1 on bad args.
set_compute_mode() {
  local want="${1-}" prev
  want="$(trim "$want")"
  want="${want,,}"
  case "$want" in
    cpu|gpu) ;;
    *)
      warn "compute mode must be cpu or gpu (got: ${want:-empty})"
      return 1
      ;;
  esac
  prev="$(compute_mode)"
  umask 077
  printf '%s\n' "$want" | atomic_write "$COMPUTE_FILE"
  chmod 600 "$COMPUTE_FILE" 2>/dev/null || true

  if [[ "$prev" == "$want" ]]; then
    info "compute mode already: $(compute_mode_display)"
  else
    info "compute mode: $prev → $want"
    info "  now: $(compute_mode_display)"
  fi

  if is_running; then
    # All on stdout so "Restart Required" stays with the explanation (no stderr race).
    echo
    echo "llmserve: llama-server is ON with the old device settings."
    echo "llmserve: Stop it (s / Ctrl+C) and start the model again to apply."
    echo "Restart Required"
  else
    info "next model start will use $(compute_mode)"
  fi
  return 0
}

base_url() {
  printf 'http://%s:%s' "$HOST" "$PORT"
}

v1_url() {
  printf '%s/v1' "$(base_url)"
}

# Atomic write: contents via stdin → path
atomic_write() {
  local dest="$1" dir tmp
  dir="$(dirname "$dest")"
  mkdir -p "$dir"
  tmp="$(mktemp -p "$dir" ".tmp.XXXXXX")"
  cat >"$tmp" || { rm -f "$tmp"; return 1; }
  chmod 600 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$dest"
}

# Resolve alias/path → RESOLVED_ALIAS RESOLVED_PATH RESOLVED_EXTRA
# Returns 0 on success, 1 on failure (does not exit — safe for interactive use).
resolve_model() {
  local want="$1"
  local line alias path args candidate f stem
  RESOLVED_ALIAS=""
  RESOLVED_PATH=""
  RESOLVED_EXTRA=""

  want="$(trim "$want")"
  if [[ -z "$want" ]]; then
    if [[ -f "$MODEL_FILE" ]]; then
      want="$(trim "$(tr -d '\n\r' <"$MODEL_FILE")")"
    fi
  fi
  if [[ -z "$want" ]]; then
    warn "no model selected"
    return 1
  fi

  if [[ -f "$MODELS_CONF" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
      IFS='|' read -r alias path args <<<"$line"
      alias="$(trim "$alias")"
      path="$(trim "$path")"
      args="$(trim "${args:-}")"
      [[ "$alias" == "$want" ]] || continue
      if [[ "$path" = /* ]]; then
        candidate="$path"
      else
        # Basename-only relative paths — reject directory traversal.
        if [[ "$path" == *"/"* || "$path" == *".."* ]]; then
          warn "models.conf path must be a filename or absolute path: $path"
          return 1
        fi
        candidate="$MODELS_DIR/$path"
      fi
      if ! usable_model_file "$candidate"; then
        warn "model file missing or unreadable for '$alias': $candidate"
        return 1
      fi
      RESOLVED_ALIAS="$alias"
      RESOLVED_PATH="$(readlink -f "$candidate" 2>/dev/null || printf '%s' "$candidate")"
      # Prefer the path under MODELS_DIR (may be symlink) for clarity when listing
      RESOLVED_PATH="$candidate"
      RESOLVED_EXTRA="$args"
      return 0
    done <"$MODELS_CONF"
  fi

  if [[ -f "$want" ]] && usable_model_file "$want"; then
    RESOLVED_ALIAS="$(basename "$want" .gguf)"
    RESOLVED_PATH="$want"
    RESOLVED_EXTRA=""
    return 0
  fi
  if usable_model_file "$MODELS_DIR/$want"; then
    RESOLVED_ALIAS="$(basename "$want" .gguf)"
    RESOLVED_PATH="$MODELS_DIR/$want"
    RESOLVED_EXTRA=""
    return 0
  fi
  if usable_model_file "$MODELS_DIR/${want}.gguf"; then
    RESOLVED_ALIAS="$want"
    RESOLVED_PATH="$MODELS_DIR/${want}.gguf"
    RESOLVED_EXTRA=""
    return 0
  fi

  shopt -s nullglob
  for f in "$MODELS_DIR"/*.gguf; do
    usable_model_file "$f" || continue
    stem="$(basename "$f" .gguf)"
    if [[ "$stem" == "$want" || "$(basename "$f")" == "$want" ]]; then
      RESOLVED_ALIAS="$stem"
      RESOLVED_PATH="$f"
      RESOLVED_EXTRA=""
      shopt -u nullglob
      return 0
    fi
  done
  shopt -u nullglob

  warn "unknown model '$want' (not in $MODELS_DIR)"
  return 1
}

# Returns 0 if our llama-server is alive.
is_running() {
  local pid exe base
  [[ -f "$PID_FILE" ]] || return 1
  pid="$(trim "$(tr -d '\n\r' <"$PID_FILE")")"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1

  # Confirm it is llama.cpp, not a recycled PID.
  if [[ -e "/proc/$pid" ]]; then
    pid_is_llama "$pid"
    return
  fi
  # Last-resort portable check
  if have ps; then
    ps -p "$pid" -o args= 2>/dev/null | grep -Eq 'llama[- ]server' && return 0
  fi
  return 1
}

current_pid() {
  [[ -f "$PID_FILE" ]] || return 1
  trim "$(tr -d '\n\r' <"$PID_FILE")"
}

write_pid() {
  local pid="$1"
  printf '%s\n' "$pid" | atomic_write "$PID_FILE"
  chmod 600 "$PID_FILE" 2>/dev/null || true
}

clear_pid() {
  rm -f "$PID_FILE"
}

# Is anything (us or otherwise) listening on HOST:PORT?
port_in_use() {
  local host="$HOST" port="$PORT"
  # Prefer bash /dev/tcp (no extra deps). Connect success ⇒ something accepts.
  if [[ "$host" == "0.0.0.0" || "$host" == "::" || "$host" == "*" ]]; then
    host="127.0.0.1"
  fi
  (exec 3<>"/dev/tcp/${host}/${port}") 2>/dev/null && { exec 3<&-; exec 3>&-; return 0; }
  return 1
}

health_ok() {
  local url key
  local -a curl_args=( -fsS --max-time 2 )
  url="$(base_url)/health"
  key="$(api_key)"
  if [[ -n "$key" ]]; then
    curl_args+=( -H "Authorization: Bearer ${key}" )
  fi
  have curl || return 1
  curl "${curl_args[@]}" "$url" >/dev/null 2>&1
}

# Split a simple args string into array name $1. Supports basic shell quoting via
# Python shlex when available; otherwise splits on whitespace only (no eval).
# shellcheck disable=SC2178
parse_args_string() {
  local -n _out="$1"
  local raw="${2-}"
  _out=()
  [[ -n "$raw" ]] || return 0
  if have python3; then
    local line
    while IFS= read -r line; do
      [[ -n "$line" ]] && _out+=("$line")
    done < <(RAW="$raw" python3 - <<'PY'
import os, shlex
for part in shlex.split(os.environ["RAW"]):
    print(part)
PY
)
  else
    # Fallback: whitespace split only. Documented limitation without python3.
    # shellcheck disable=SC2206
    _out=($raw)
  fi
}

build_server_args() {
  local alias="$1" model_path="$2" extra="$3"
  local -a args=() global_extra=() extra_arr=()

  # Base command: llama server --host 0.0.0.0 --port 8080 --jinja  (+ --model)
  args+=(--host "$HOST")
  args+=(--port "$PORT")
  args+=(--jinja)
  args+=(--model "$model_path")
  args+=(--alias "$alias")
  args+=(--ctx-size "$CTX_SIZE")
  args+=(--n-gpu-layers "$(effective_n_gpu_layers)")
  args+=(--threads "$THREADS")

  if [[ "${NO_WEBUI}" == "1" ]]; then
    args+=(--no-webui)
  fi

  # Only enforce auth when a non-empty key is configured.
  ensure_api_key
  if auth_enabled; then
    args+=(--api-key-file "$API_KEY_FILE")
  fi

  parse_args_string global_extra "${EXTRA_ARGS:-}"
  parse_args_string extra_arr "$extra"
  # User flags (/set) and GPU settings (/comconfig) from state/*.json.
  local -a user_flags=()
  if have python3 && [[ -f "$ROOT/lib/llamaflags.py" ]]; then
    parse_args_string user_flags "$(LLMSERVE_ROOT="$ROOT" LLAMA_SERVER_BIN="${LLAMA_SERVER_BIN:-}" \
      python3 "$ROOT/lib/llamaflags.py" args "$(compute_mode)" 2>/dev/null || true)"
  fi
  # Order: global config < user flags < per-model; compute mode cpu is forced last.
  args+=("${global_extra[@]}")
  args+=("${user_flags[@]}")
  args+=("${extra_arr[@]}")
  if [[ "$(compute_mode)" == "cpu" ]]; then
    # Force CPU/DRAM even if EXTRA_ARGS / models.conf set -ngl.
    args+=(--n-gpu-layers 0)
  fi

  printf '%s\0' "${args[@]}"
}

# Truncate log if it grew huge from a previous runaway session.
rotate_log_if_needed() {
  local max_bytes=10485760  # 10 MiB
  local size=0
  [[ -f "$LOG_FILE" ]] || return 0
  size="$(wc -c <"$LOG_FILE" | tr -d ' ')"
  if (( size > max_bytes )); then
    mv -f "$LOG_FILE" "${LOG_FILE}.old" 2>/dev/null || true
  fi
}

write_opencode_config() {
  local alias="$1"
  local key base conf_dir tmp proj
  key="$(api_key)"
  base="$(v1_url)"
  conf_dir="$(dirname "$OPENCODE_CONFIG")"
  mkdir -p "$conf_dir"
  proj="$ROOT/opencode.json"
  tmp="$(mktemp -p "${TMPDIR:-/tmp}" "llmserve-oc.XXXXXX")"

  if ! have python3; then
    rm -f "$tmp"
    warn "python3 required to write OpenCode config safely; skipped"
    return 1
  fi

  API_KEY_VALUE="$key" BASE_URL="$base" MODEL_ALIAS="$alias" OPENCODE_OUT="$tmp" \
    EXISTING="$OPENCODE_CONFIG" python3 - <<'PY'
import json, os, pathlib, sys
out = pathlib.Path(os.environ["OPENCODE_OUT"])
existing_path = pathlib.Path(os.environ["EXISTING"])
base = os.environ["BASE_URL"]
alias = os.environ["MODEL_ALIAS"]
key = os.environ.get("API_KEY_VALUE") or "not-needed"

# Reject characters that would make a hostile model id in UI/config
if not alias or any(c in alias for c in "/\\\0"):
    print("invalid model alias", file=sys.stderr)
    sys.exit(1)

cfg = {}
if existing_path.is_file():
    try:
        cfg = json.loads(existing_path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}

cfg.setdefault("$schema", "https://opencode.ai/config.json")
providers = cfg.setdefault("provider", {})
if not isinstance(providers, dict):
    providers = {}
    cfg["provider"] = providers
llama = providers.setdefault("llama.cpp", {})
if not isinstance(llama, dict):
    llama = {}
    providers["llama.cpp"] = llama
llama["npm"] = "@ai-sdk/openai-compatible"
llama["name"] = "llama-server (local)"
opts = llama.setdefault("options", {})
if not isinstance(opts, dict):
    opts = {}
    llama["options"] = opts
opts["baseURL"] = base
opts["apiKey"] = key
opts["timeout"] = False
models = llama.setdefault("models", {})
if not isinstance(models, dict):
    models = {}
    llama["models"] = models
models[alias] = {
    "name": f"{alias} (local)",
    "tools": True,
}
cfg["model"] = f"llama.cpp/{alias}"
out.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
PY

  chmod 600 "$tmp"
  cp -f "$tmp" "$proj"
  chmod 600 "$proj"
  mv -f "$tmp" "$OPENCODE_CONFIG"
  chmod 600 "$OPENCODE_CONFIG"
  info "OpenCode config updated: $OPENCODE_CONFIG"
  info "default model: llama.cpp/$alias"
}

require_bash4
validate_config
validate_voice_config
