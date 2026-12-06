#!/usr/bin/env bash
# Voice helpers (Whisper STT + Piper TTS). Sourced by bin/llmserve — do not execute directly.

VOICE_DIR="${VOICE_DIR:-$ROOT/vendor}"
WHISPER_DIR="${WHISPER_DIR:-$VOICE_DIR/whisper}"
PIPER_DIR="${PIPER_DIR:-$VOICE_DIR/piper}"

WHISPER_BIN="${WHISPER_BIN:-$WHISPER_DIR/bin/whisper-server}"
WHISPER_LIB="${WHISPER_LIB:-$WHISPER_DIR/lib}"
WHISPER_MODEL="${WHISPER_MODEL:-$WHISPER_DIR/models/ggml-base.en.bin}"
WHISPER_PORT="${WHISPER_PORT:-8081}"
WHISPER_PID_FILE="${WHISPER_PID_FILE:-$STATE_DIR/whisper.pid}"
WHISPER_LOG_FILE="${WHISPER_LOG_FILE:-$LOG_DIR/whisper.log}"
WHISPER_PUBLIC="${WHISPER_PUBLIC:-$WHISPER_DIR/public}"
WHISPER_TMP_DIR="${WHISPER_TMP_DIR:-$STATE_DIR/whisper-tmp}"

PIPER_BIN="${PIPER_BIN:-$PIPER_DIR/piper}"
PIPER_HTTP="${PIPER_HTTP:-$ROOT/lib/piper_http.py}"
PIPER_VOICE="${PIPER_VOICE:-en_US-lessac-medium}"
PIPER_MODEL="${PIPER_MODEL:-$PIPER_DIR/voices/${PIPER_VOICE}.onnx}"
PIPER_PORT="${PIPER_PORT:-8082}"
PIPER_PID_FILE="${PIPER_PID_FILE:-$STATE_DIR/piper.pid}"
PIPER_LOG_FILE="${PIPER_LOG_FILE:-$LOG_DIR/piper.log}"

VOICE_START_TIMEOUT="${VOICE_START_TIMEOUT:-90}"
VOICE_STOP_WAIT="${VOICE_STOP_WAIT:-20}"

# Display / client-facing URLs (may show 0.0.0.0 when bound to all interfaces).
whisper_url() { printf 'http://%s:%s' "$HOST" "$WHISPER_PORT"; }
piper_url()   { printf 'http://%s:%s' "$HOST" "$PIPER_PORT"; }

# Loopback base for health probes (never use 0.0.0.0 / :: as a client address).
_voice_probe_host() {
  local host="$HOST"
  if [[ "$host" == "0.0.0.0" || "$host" == "::" || "$host" == "*" || -z "$host" ]]; then
    host="127.0.0.1"
  fi
  printf '%s' "$host"
}

whisper_probe_url() { printf 'http://%s:%s' "$(_voice_probe_host)" "$WHISPER_PORT"; }
piper_probe_url()   { printf 'http://%s:%s' "$(_voice_probe_host)" "$PIPER_PORT"; }

_voice_port_in_use() {
  local port="$1" host
  host="$(_voice_probe_host)"
  (exec 3<>"/dev/tcp/${host}/${port}") 2>/dev/null && { exec 3<&-; exec 3>&-; return 0; }
  return 1
}

_wait_port_free() {
  local port="$1" label="$2" waited=0 max="${3:-$VOICE_STOP_WAIT}"
  while (( waited < max )); do
    _voice_port_in_use "$port" || return 0
    sleep 0.2
    waited=$((waited + 1))
  done
  warn "$label port $port still busy after stop"
  return 1
}

_pid_alive() {
  local pidfile="$1" needle="${2:-}"
  local pid
  [[ -f "$pidfile" ]] || return 1
  pid="$(trim "$(tr -d '\n\r' <"$pidfile")")"
  if [[ ! "$pid" =~ ^[0-9]+$ ]]; then
    rm -f "$pidfile"
    return 1
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    rm -f "$pidfile"
    return 1
  fi
  if [[ -n "$needle" && -r "/proc/$pid/cmdline" ]]; then
    if ! tr '\0' ' ' <"/proc/$pid/cmdline" | grep -q "$needle"; then
      # Stale pid recycled by unrelated process
      rm -f "$pidfile"
      return 1
    fi
  fi
  return 0
}

whisper_running() { _pid_alive "$WHISPER_PID_FILE" 'whisper-server'; }
piper_running()   { _pid_alive "$PIPER_PID_FILE" 'piper_http.py'; }

voice_running() {
  whisper_running && piper_running
}

voice_installed() {
  [[ -x "$WHISPER_BIN" ]] \
    && usable_model_file "$WHISPER_MODEL" \
    && [[ -x "$PIPER_BIN" ]] \
    && usable_model_file "$PIPER_MODEL" \
    && [[ -f "$PIPER_HTTP" ]]
}

_voice_health() {
  local url="$1"
  have curl || return 1
  curl -fsS --max-time 3 "$url" >/dev/null 2>&1
}

whisper_health_ok() { _voice_health "$(whisper_probe_url)/"; }
piper_health_ok()   { _voice_health "$(piper_probe_url)/health"; }

# Kill pid + process group + /proc descendants.
_voice_kill_tree() {
  local pid="$1" p
  local -a tree=()
  [[ "$pid" =~ ^[0-9]+$ ]] || return 0
  if [[ -d /proc/$pid ]]; then
    mapfile -t tree < <(
      _walk() {
        local root="$1" c
        printf '%s\n' "$root"
        shopt -s nullglob
        for c in /proc/[0-9]*; do
          local ppid
          ppid="$(awk '/^PPid:/{print $2; exit}' "$c/status" 2>/dev/null || true)"
          if [[ "$ppid" == "$root" ]]; then
            _walk "${c##*/}"
          fi
        done
        shopt -u nullglob
      }
      _walk "$pid" | sort -u
    )
  else
    tree=("$pid")
  fi
  kill -KILL -- "-$pid" 2>/dev/null || true
  kill -KILL -- "$pid" 2>/dev/null || true
  for p in "${tree[@]+"${tree[@]}"}"; do
    kill -KILL -- "$p" 2>/dev/null || true
  done
}

# Cmdline looks like our voice service for this port.
_voice_is_ours() {
  local pid="$1" needle="$2" port="$3" cmd
  [[ "$pid" =~ ^[0-9]+$ && -r "/proc/$pid/cmdline" ]] || return 1
  cmd="$(tr '\0' ' ' <"/proc/$pid/cmdline")"
  [[ "$cmd" == *"$needle"* ]] || return 1
  [[ "$cmd" =~ --port(=|[[:space:]]+)$port([[:space:]]|$) ]]
}

_voice_find_pids() {
  local needle="$1" port="$2" p
  shopt -s nullglob
  for p in /proc/[0-9]*; do
    _voice_is_ours "${p##*/}" "$needle" "$port" && printf '%s\n' "${p##*/}"
  done
  shopt -u nullglob
}

# Either voice service still up (pidfile or live cmdline on our ports).
voice_any_running() {
  whisper_running && return 0
  piper_running && return 0
  _voice_find_pids "whisper-server" "$WHISPER_PORT" | grep -q . && return 0
  _voice_find_pids "piper_http.py" "$PIPER_PORT" | grep -q . && return 0
  return 1
}

# PIDs listening on TCP port (best-effort; may be empty without privileges).
_voice_pids_listening() {
  local port="$1" line pid
  if have ss; then
    while IFS= read -r line; do
      while [[ "$line" =~ pid=([0-9]+) ]]; do
        printf '%s\n' "${BASH_REMATCH[1]}"
        line="${line#*pid=${BASH_REMATCH[1]}}"
      done
    done < <(ss -ltnp 2>/dev/null | grep -E ":${port}\\b" || true)
  fi
  if have fuser; then
    for pid in $(fuser "${port}/tcp" 2>/dev/null || true); do
      [[ "$pid" =~ ^[0-9]+$ ]] && printf '%s\n' "$pid"
    done
  fi
}

# True if cmdline is a voice process we own (any of our needles).
_voice_cmdline_is_voice() {
  local pid="$1" cmd
  [[ -r "/proc/$pid/cmdline" ]] || return 1
  cmd="$(tr '\0' ' ' <"/proc/$pid/cmdline")"
  [[ "$cmd" == *whisper-server* || "$cmd" == *piper_http.py* || "$cmd" == *"/piper "* || "$cmd" == *"/piper" ]]
}

# HARD stop one voice service: pidfile + cmdline sweep + port listeners + wait free.
# Does NOT touch the LLM (llama-server / $PORT).
_voice_stop_service() {
  local pidfile="$1" label="$2" needle="$3" port="$4"
  local pid waited=0 p any=0
  local -a targets=()

  if [[ -f "$pidfile" ]]; then
    pid="$(trim "$(tr -d '\n\r' <"$pidfile")")"
    if [[ "$pid" =~ ^[0-9]+$ ]]; then
      targets+=("$pid")
    fi
  fi
  while IFS= read -r p; do
    [[ -n "$p" ]] && targets+=("$p")
  done < <(_voice_find_pids "$needle" "$port" | sort -u)
  while IFS= read -r p; do
    [[ -n "$p" ]] || continue
    if _voice_is_ours "$p" "$needle" "$port" || _voice_cmdline_is_voice "$p"; then
      targets+=("$p")
    fi
  done < <(_voice_pids_listening "$port" | sort -u)

  if (( ${#targets[@]} > 0 )); then
    mapfile -t targets < <(printf '%s\n' "${targets[@]}" | sort -u)
    info "HARD STOP $label — ${#targets[@]} pid(s) on :$port"
    for p in "${targets[@]}"; do
      _voice_kill_tree "$p"
      any=1
    done
  fi

  # Re-sweep until nothing ours remains on this port.
  while (( waited < 20 )); do
    targets=()
    while IFS= read -r p; do
      [[ -n "$p" ]] && targets+=("$p")
    done < <({
      _voice_find_pids "$needle" "$port"
      _voice_pids_listening "$port"
    } | sort -u)
    local -a still=()
    for p in "${targets[@]+"${targets[@]}"}"; do
      [[ -n "$p" ]] || continue
      if _voice_is_ours "$p" "$needle" "$port" || _voice_cmdline_is_voice "$p"; then
        still+=("$p")
      fi
    done
    (( ${#still[@]} > 0 )) || break
    for p in "${still[@]}"; do
      warn "sweeping leftover $label pid $p"
      _voice_kill_tree "$p"
      any=1
    done
    sleep 0.2
    waited=$((waited + 1))
  done

  rm -f "$pidfile"

  # Last resort: if our port is still held by a voice-looking process, fuser -k.
  if _voice_port_in_use "$port"; then
    local foreign=0
    while IFS= read -r p; do
      [[ -n "$p" ]] || continue
      if _voice_cmdline_is_voice "$p" || _voice_is_ours "$p" "$needle" "$port"; then
        _voice_kill_tree "$p"
        any=1
      else
        foreign=1
      fi
    done < <(_voice_pids_listening "$port" | sort -u)
    if _voice_port_in_use "$port" && have fuser && (( foreign == 0 )); then
      warn "forcing $label port $port closed (fuser)"
      fuser -k "${port}/tcp" 2>/dev/null || true
      any=1
      sleep 0.3
    fi
  fi

  _wait_port_free "$port" "$label" 25 || return 1
  return 0
}

stop_whisper() {
  _voice_stop_service "$WHISPER_PID_FILE" "whisper" "whisper-server" "$WHISPER_PORT"
}

stop_piper() {
  # HTTP wrapper owns :PIPER_PORT; tree kill also reaps the piper binary child.
  _voice_stop_service "$PIPER_PID_FILE" "piper" "piper_http.py" "$PIPER_PORT"
}

# Fully shut down Whisper + Piper and free :WHISPER_PORT / :PIPER_PORT.
# Never touches llama-server / LLM $PORT — voice and LLM are independent.
stop_voice() {
  local w_rc=0 p_rc=0

  stop_whisper || w_rc=$?
  stop_piper || p_rc=$?
  rm -f "$WHISPER_PID_FILE" "$PIPER_PID_FILE"

  # Drop ephemeral whisper upload leftovers (not the model weights).
  if [[ -d "$WHISPER_TMP_DIR" ]]; then
    find "$WHISPER_TMP_DIR" -mindepth 1 -maxdepth 1 -delete 2>/dev/null || true
  fi

  if whisper_health_ok 2>/dev/null; then
    warn "whisper still answering HTTP on :$WHISPER_PORT"
    w_rc=1
  fi
  if piper_health_ok 2>/dev/null; then
    warn "piper still answering HTTP on :$PIPER_PORT"
    p_rc=1
  fi

  if (( w_rc != 0 || p_rc != 0 )) || _voice_port_in_use "$WHISPER_PORT" || _voice_port_in_use "$PIPER_PORT"; then
    warn "voice OFF incomplete — check: ss -ltnp | grep -E ':$WHISPER_PORT|:$PIPER_PORT'"
    info "voice OFF (LLM on :$PORT was not touched)"
    return 1
  fi

  info "voice OFF — whisper :$WHISPER_PORT and piper :$PIPER_PORT closed (LLM untouched)"
  return 0
}

_rotate_log() {
  local f="$1" max_bytes=5242880
  local size=0
  [[ -f "$f" ]] || return 0
  size="$(wc -c <"$f" | tr -d ' ')"
  if (( size > max_bytes )); then
    mv -f "$f" "${f}.old" 2>/dev/null || true
  fi
}

_start_daemon() {
  local pidfile="$1" logfile="$2"
  shift 2
  local pid
  mkdir -p "$(dirname "$pidfile")" "$(dirname "$logfile")"
  _rotate_log "$logfile"
  : >>"$logfile"
  chmod 600 "$logfile" 2>/dev/null || true
  if have setsid; then
    setsid "$@" >>"$logfile" 2>&1 </dev/null &
  else
    nohup "$@" >>"$logfile" 2>&1 </dev/null &
  fi
  pid=$!
  printf '%s\n' "$pid" | atomic_write "$pidfile"
  chmod 600 "$pidfile" 2>/dev/null || true
  disown "$pid" 2>/dev/null || true
  printf '%s' "$pid"
}

_ensure_whisper_public() {
  mkdir -p "$WHISPER_PUBLIC" "$WHISPER_TMP_DIR"
  # Minimal index so GET / is a cheap readiness probe (whisper-server serves this dir).
  if [[ ! -f "$WHISPER_PUBLIC/index.html" ]]; then
    printf '%s\n' '<!doctype html><title>llmserve whisper</title><p>ok</p>' \
      >"$WHISPER_PUBLIC/index.html"
  fi
}

start_whisper() {
  local pid waited=0
  local -a args=()

  # Reap stale pidfile
  whisper_running || rm -f "$WHISPER_PID_FILE"

  if whisper_running; then
    if whisper_health_ok; then
      info "whisper already ON (pid $(trim "$(tr -d '\n\r' <"$WHISPER_PID_FILE")"))"
      return 0
    fi
    warn "whisper pid alive but unhealthy — restarting"
    stop_whisper
  fi

  [[ -x "$WHISPER_BIN" ]] || die "whisper-server missing — run ./install.sh"
  usable_model_file "$WHISPER_MODEL" || die "whisper model missing: $WHISPER_MODEL — run ./install.sh"

  if _voice_port_in_use "$WHISPER_PORT"; then
    die "port $(_voice_probe_host):$WHISPER_PORT already in use"
  fi

  _ensure_whisper_public

  args=(
    "$WHISPER_BIN"
    --model "$WHISPER_MODEL"
    --host "$HOST"
    --port "$WHISPER_PORT"
    --inference-path /inference
    --public "$WHISPER_PUBLIC"
    --tmp-dir "$WHISPER_TMP_DIR"
  )
  if have ffmpeg; then
    args+=(--convert)
  fi

  info "starting whisper on $HOST:$WHISPER_PORT"
  if [[ -d "$WHISPER_LIB" ]]; then
    export LD_LIBRARY_PATH="${WHISPER_LIB}:${LD_LIBRARY_PATH:-}"
  fi
  pid="$(_start_daemon "$WHISPER_PID_FILE" "$WHISPER_LOG_FILE" \
    env "LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-}" "${args[@]}")"

  while (( waited < VOICE_START_TIMEOUT )); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$WHISPER_PID_FILE"
      warn "whisper exited early — see $WHISPER_LOG_FILE"
      return 1
    fi
    # Require HTTP readiness, not just a bound port (model must be loaded).
    if whisper_health_ok; then
      info "whisper ON (pid $pid)  $(whisper_url)"
      return 0
    fi
    sleep 0.5
    waited=$((waited + 1))
  done
  stop_whisper
  warn "whisper start timed out — see $WHISPER_LOG_FILE"
  return 1
}

start_piper() {
  local pid waited=0

  piper_running || rm -f "$PIPER_PID_FILE"

  if piper_running; then
    if piper_health_ok; then
      info "piper already ON (pid $(trim "$(tr -d '\n\r' <"$PIPER_PID_FILE")"))"
      return 0
    fi
    warn "piper pid alive but unhealthy — restarting"
    stop_piper
  fi

  [[ -x "$PIPER_BIN" ]] || die "piper binary missing — run ./install.sh"
  usable_model_file "$PIPER_MODEL" || die "piper voice missing: $PIPER_MODEL — run ./install.sh"
  [[ -f "$PIPER_HTTP" ]] || die "missing $PIPER_HTTP"
  have python3 || die "python3 required for piper HTTP wrapper"

  if _voice_port_in_use "$PIPER_PORT"; then
    warn "port $(_voice_probe_host):$PIPER_PORT already in use"
    return 1
  fi

  info "starting piper on $HOST:$PIPER_PORT"
  # Official Piper tarball ships libonnxruntime next to the binary.
  export LD_LIBRARY_PATH="$(dirname "$PIPER_BIN"):${LD_LIBRARY_PATH:-}"
  pid="$(_start_daemon "$PIPER_PID_FILE" "$PIPER_LOG_FILE" \
    env "LD_LIBRARY_PATH=$LD_LIBRARY_PATH" \
    python3 "$PIPER_HTTP" \
      --host "$HOST" \
      --port "$PIPER_PORT" \
      --piper "$PIPER_BIN" \
      --model "$PIPER_MODEL")"

  while (( waited < VOICE_START_TIMEOUT )); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PIPER_PID_FILE"
      warn "piper exited early — see $PIPER_LOG_FILE"
      return 1
    fi
    if piper_health_ok; then
      info "piper ON (pid $pid)  $(piper_url)"
      return 0
    fi
    sleep 0.5
    waited=$((waited + 1))
  done
  stop_piper
  warn "piper start timed out — see $PIPER_LOG_FILE"
  return 1
}

start_voice() {
  voice_installed || die "voice packages not installed — run ./install.sh"

  # Fast path: both healthy → do not bounce processes.
  if whisper_running && piper_running && whisper_health_ok && piper_health_ok; then
    info "voice already ON — STT $(whisper_url)  TTS $(piper_url)"
    return 0
  fi

  if ! start_whisper; then
    die "failed to start whisper"
  fi
  if ! start_piper; then
    warn "piper failed — rolling back whisper"
    stop_whisper
    die "failed to start piper"
  fi
  info "voice ON — STT $(whisper_url)  TTS $(piper_url)"
}

voice_status_lines() {
  local w="OFF" p="OFF"
  # Clean stale pidfiles when reporting
  if whisper_running; then
    w="ON (pid $(trim "$(tr -d '\n\r' <"$WHISPER_PID_FILE")"))"
  else
    rm -f "$WHISPER_PID_FILE"
  fi
  if piper_running; then
    p="ON (pid $(trim "$(tr -d '\n\r' <"$PIPER_PID_FILE")"))"
  else
    rm -f "$PIPER_PID_FILE"
  fi
  # Keep labels ASCII and stable for scripts/greps.
  printf '  whisper: %s  %s\n' "$w" "$(whisper_url)"
  printf '  piper:   %s  %s\n' "$p" "$(piper_url)"
  if voice_installed; then
    printf '  voice:   installed (always OFF until /voice on — never auto-starts)\n'
  else
    printf '  voice:   not installed (run ./install.sh)\n'
  fi
}

validate_voice_config() {
  local wp pp
  wp="$(trim "${WHISPER_PORT:-}")"
  pp="$(trim "${PIPER_PORT:-}")"
  [[ "$wp" =~ ^[0-9]+$ ]] || die "WHISPER_PORT must be an integer"
  [[ "$pp" =~ ^[0-9]+$ ]] || die "PIPER_PORT must be an integer"
  (( wp >= 1 && wp <= 65535 )) || die "WHISPER_PORT out of range"
  (( pp >= 1 && pp <= 65535 )) || die "PIPER_PORT out of range"
  (( wp != PORT )) || die "WHISPER_PORT must differ from LLM PORT ($PORT)"
  (( pp != PORT )) || die "PIPER_PORT must differ from LLM PORT ($PORT)"
  (( wp != pp )) || die "WHISPER_PORT and PIPER_PORT must differ"
  WHISPER_PORT="$wp"
  PIPER_PORT="$pp"
}
