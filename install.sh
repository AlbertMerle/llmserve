#!/usr/bin/env bash
# Drop-in setup for a fresh Arch (or similar) server.
# PATH symlink + curl-downloaded Whisper (STT) and Piper (TTS) into ./vendor/
# (Nothing under vendor/ is shipped — copy this tree to USB without vendor/, run install.sh on the target.)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"

VOICE_DIR="${VOICE_DIR:-$ROOT/vendor}"
WHISPER_DIR="${WHISPER_DIR:-$VOICE_DIR/whisper}"
PIPER_DIR="${PIPER_DIR:-$VOICE_DIR/piper}"

WHISPER_CPP_RELEASE="${WHISPER_CPP_RELEASE:-b5454}"
WHISPER_MODEL_NAME="${WHISPER_MODEL_NAME:-base.en}"
PIPER_VERSION="${PIPER_VERSION:-2023.11.14-2}"
PIPER_VOICE="${PIPER_VOICE:-en_US-lessac-medium}"
PIPER_VOICE_LANG="${PIPER_VOICE_LANG:-en}"
PIPER_VOICE_LOCALE="${PIPER_VOICE_LOCALE:-en_US}"
PIPER_VOICE_NAME="${PIPER_VOICE_NAME:-lessac}"
PIPER_VOICE_QUALITY="${PIPER_VOICE_QUALITY:-medium}"

SKIP_VOICE=0
SKIP_LLAMA=0
SKIP_FIREWALL=0
for arg in "$@"; do
  case "$arg" in
    --skip-voice) SKIP_VOICE=1 ;;
    --skip-llama) SKIP_LLAMA=1 ;;
    --skip-firewall) SKIP_FIREWALL=1 ;;
    -h|--help)
      cat <<EOF
Usage: ./install.sh [--skip-voice] [--skip-llama] [--skip-firewall]

  Installs llama.cpp (pacman -S llama-cpp / brew) if missing, sets up llmserve on PATH, installs ufw if missing and opens TCP 8080/8081/8082 to the local network (private ranges only), and downloads voice packages into vendor/ (via curl):
    Whisper STT  →  port 8081  (prebuilt whisper.cpp whisper-server)
    Piper TTS    →  port 8082  (HTTP wrapper around Piper)

  Voice model weights are downloaded here too (not shipped in the repo).
  LLM .gguf files go in models/ separately — also not shipped.

  Copy to another machine: rsync this folder excluding vendor/, state/, logs/, models/*.gguf
  then on the target: ./install.sh

  Voice stays OFF until:  llmserve → /voice on   (or: llmserve voice on)

  --skip-firewall Do not install ufw / open ports
  --skip-llama   Do not install llama.cpp
  --skip-voice   Only install the llmserve symlink (no Whisper/Piper)
EOF
      exit 0
      ;;
  esac
done

_have() { command -v "$1" >/dev/null 2>&1; }

_voice_die() { printf 'install.sh (voice): %s\n' "$*" >&2; exit 1; }
_voice_info() { printf 'install.sh (voice): %s\n' "$*"; }

# curl -fL download to dest (skip if dest exists and non-empty).
_curl_get() {
  local url="$1" dest="$2"
  mkdir -p "$(dirname "$dest")"
  if [[ -f "$dest" && -s "$dest" ]]; then
    _voice_info "already have $(basename "$dest")"
    return 0
  fi
  _have curl || _voice_die "curl required (pacman -S curl)"
  _voice_info "curl → $(basename "$dest")"
  local tmp
  tmp="$(mktemp "${dest}.tmp.XXXXXX")"
  curl -fL --retry 3 --retry-delay 2 -o "$tmp" "$url" || { rm -f "$tmp"; return 1; }
  mv -f "$tmp" "$dest"
}

_detect_piper_asset() {
  case "$(uname -m)" in
    x86_64|amd64)  printf '%s' "linux_x86_64" ;;
    aarch64|arm64) printf '%s' "linux_aarch64" ;;
    armv7l|armhf)  printf '%s' "linux_armv7l" ;;
    *) _voice_die "unsupported CPU for Piper: $(uname -m)" ;;
  esac
}

_detect_whisper_asset() {
  case "$(uname -m)" in
    x86_64|amd64)  printf '%s' "whisper-bin-ubuntu-x64.tar.gz" ;;
    aarch64|arm64) printf '%s' "whisper-bin-ubuntu-arm64.tar.gz" ;;
    *) _voice_die "unsupported CPU for Whisper prebuilt: $(uname -m) (need x86_64 or aarch64)" ;;
  esac
}

_install_piper() {
  local asset tarball url stage onnx json base hf
  asset="$(_detect_piper_asset)"
  mkdir -p "$PIPER_DIR/voices"
  tarball="$VOICE_DIR/piper_${asset}.tar.gz"
  url="https://github.com/rhasspy/piper/releases/download/${PIPER_VERSION}/piper_${asset}.tar.gz"

  if [[ ! -x "$PIPER_DIR/piper" ]]; then
    _curl_get "$url" "$tarball"
    stage="$(mktemp -d "$VOICE_DIR/piper-extract.XXXXXX")"
    tar -xzf "$tarball" -C "$stage"
    if [[ -d "$stage/piper" ]]; then
      cp -a "$stage/piper/." "$PIPER_DIR/"
    else
      cp -a "$stage/." "$PIPER_DIR/"
    fi
    rm -rf "$stage"
    chmod +x "$PIPER_DIR/piper" 2>/dev/null || true
    [[ -x "$PIPER_DIR/piper" ]] || _voice_die "piper binary missing after extract"
    _voice_info "piper binary: $PIPER_DIR/piper"
  else
    _voice_info "piper binary already present"
  fi

  onnx="$PIPER_DIR/voices/${PIPER_VOICE}.onnx"
  json="$PIPER_DIR/voices/${PIPER_VOICE}.onnx.json"
  hf="https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0"
  base="${hf}/${PIPER_VOICE_LANG}/${PIPER_VOICE_LOCALE}/${PIPER_VOICE_NAME}/${PIPER_VOICE_QUALITY}"
  _curl_get "${base}/${PIPER_VOICE}.onnx" "$onnx"
  _curl_get "${base}/${PIPER_VOICE}.onnx.json" "$json"
  _voice_info "piper voice: $onnx"
}

_install_whisper() {
  local asset url tarball stage top bin lib f
  mkdir -p "$WHISPER_DIR/bin" "$WHISPER_DIR/lib" "$WHISPER_DIR/models"

  if [[ -x "$WHISPER_DIR/bin/whisper-server" ]] \
    && [[ ! -f "$WHISPER_DIR/lib/libwhisper.so" && ! -f "$WHISPER_DIR/lib/libwhisper.so.1" ]]; then
    if ldd "$WHISPER_DIR/bin/whisper-server" 2>/dev/null | grep -q 'not found'; then
      _voice_info "replacing whisper-server (shared libs missing — re-downloading prebuilt bundle)"
      rm -f "$WHISPER_DIR/bin/whisper-server"
    fi
  fi

  if [[ ! -x "$WHISPER_DIR/bin/whisper-server" ]]; then
    asset="$(_detect_whisper_asset)"
    url="https://github.com/ggml-org/whisper.cpp/releases/download/${WHISPER_CPP_RELEASE}/${asset}"
    tarball="$VOICE_DIR/${asset}"
    _curl_get "$url" "$tarball"
    stage="$(mktemp -d "$VOICE_DIR/whisper-extract.XXXXXX")"
    tar -xzf "$tarball" -C "$stage"
    top="$(find "$stage" -mindepth 1 -maxdepth 1 -type d | head -1)"
    [[ -n "$top" && -x "$top/whisper-server" ]] || _voice_die "whisper-server not in release tarball"
    cp -f "$top/whisper-server" "$WHISPER_DIR/bin/whisper-server"
    chmod +x "$WHISPER_DIR/bin/whisper-server"
    shopt -s nullglob
    for f in "$top"/*.so "$top"/*.so.*; do
      cp -f "$f" "$WHISPER_DIR/lib/"
    done
    shopt -u nullglob
    rm -rf "$stage"
    _voice_info "whisper-server: $WHISPER_DIR/bin/whisper-server"
  else
    _voice_info "whisper-server already present"
  fi

  local model_path model_url
  model_path="$WHISPER_DIR/models/ggml-${WHISPER_MODEL_NAME}.bin"
  model_url="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-${WHISPER_MODEL_NAME}.bin"
  _curl_get "$model_url" "$model_path"
  _voice_info "whisper model: $model_path"
}

_install_voice_all() {
  mkdir -p "$VOICE_DIR" "$WHISPER_DIR" "$PIPER_DIR"
  # Drop legacy cmake source trees from older installs (keeps USB copies small).
  rm -rf "$VOICE_DIR/whisper.cpp-src" "$VOICE_DIR/whisper.cpp-"*.tar.gz 2>/dev/null || true
  _install_piper
  _install_whisper
  chmod +x "$ROOT/lib/piper_http.py" 2>/dev/null || true
  echo
  _voice_info "voice ready under $VOICE_DIR"
  _voice_info "  Whisper → $WHISPER_DIR/bin/whisper-server  model ggml-${WHISPER_MODEL_NAME}.bin"
  _voice_info "  Piper   → $PIPER_DIR/piper  voice ${PIPER_VOICE}.onnx"
  _voice_info "Enable: llmserve  then  /voice on"
}

# llama.cpp is installed explicitly (never assumed present).
_llama_present() { _have llama || _have llama-server; }

# True when $1 is an executable llama-server / llama binary that reports a GPU backend.
_llama_has_gpu() {
  local bin="$1"
  [[ -n "$bin" && -x "$bin" ]] || return 1
  "$bin" --list-devices 2>/dev/null | grep -qE '^[[:space:]]+(CUDA|Vulkan|SYCL|Metal|ROCm|GPU)'
}

# Path from config.env LLAMA_SERVER_BIN (may be absolute).
_llama_server_bin_from_config() {
  local raw=""
  # shellcheck source=/dev/null
  raw="$(ROOT="$ROOT" bash -c 'source "$ROOT/config.env" 2>/dev/null; echo "${LLAMA_SERVER_BIN:-}"')"
  printf '%s' "$raw"
}

_install_llama_cpp() {
  local cfg_bin want_bin
  cfg_bin="$(_llama_server_bin_from_config)"
  if [[ -n "$cfg_bin" && -x "$cfg_bin" ]]; then
    if _llama_has_gpu "$cfg_bin"; then
      printf 'install.sh (llama.cpp): %s (GPU backend OK)\n' "$cfg_bin"
      return 0
    fi
    printf 'install.sh (llama.cpp): %s has no GPU — rebuilding with Vulkan\n' "$cfg_bin"
    chmod +x "$ROOT/lib/build-llama-vulkan.sh" 2>/dev/null || true
    LLAMACPP_SRC="${LLAMACPP_SRC:-$(dirname "$(dirname "$cfg_bin")")}" \
      "$ROOT/lib/build-llama-vulkan.sh"
    _llama_has_gpu "$cfg_bin" || {
      echo "install.sh (llama.cpp): Vulkan build finished but no GPU listed — check vulkan-intel" >&2
      exit 1
    }
    return 0
  fi

  if [[ -n "${LLAMACPP_SRC:-}" && -d "$LLAMACPP_SRC" ]]; then
    printf 'install.sh (llama.cpp): building from LLAMACPP_SRC=%s (Vulkan)\n' "$LLAMACPP_SRC"
    chmod +x "$ROOT/lib/build-llama-vulkan.sh" 2>/dev/null || true
    "$ROOT/lib/build-llama-vulkan.sh"
    want_bin="${LLAMACPP_BUILD:-$LLAMACPP_SRC/build}/bin/llama-server"
    [[ -x "$want_bin" ]] || { echo "install.sh: llama.cpp build FAILED" >&2; exit 1; }
    return 0
  fi

  if _llama_present; then
    if command -v llama-server >/dev/null; then
      _llama_has_gpu "$(command -v llama-server)" || {
        echo "install.sh (llama.cpp): PATH llama-server has no GPU (distro build is often CPU-only)" >&2
        echo "  Set LLAMA_SERVER_BIN in config.env to a Vulkan build, or:" >&2
        echo "  LLAMACPP_SRC=~/llamacpp/llama.cpp ./install.sh" >&2
      }
    fi
    printf 'install.sh (llama.cpp): already installed (%s)\n' "$(command -v llama || command -v llama-server)"
    return 0
  fi
  printf 'install.sh (llama.cpp): not found — installing\n'
  local sudo=""
  [[ $EUID -eq 0 ]] || sudo="sudo"
  if _have pacman; then
    $sudo pacman -S --needed --noconfirm llama-cpp \
      vulkan-icd-loader vulkan-intel shaderc spirv-headers vulkan-headers \
      || echo "install.sh (llama.cpp): pacman failed — if it said 'target not found', run: sudo pacman -Syu  then re-run ./install.sh" >&2
    echo "install.sh (llama.cpp): Arch llama-cpp is often CPU-only; for Intel iGPU Vulkan use:" >&2
    echo "  LLAMACPP_SRC=~/llamacpp/llama.cpp ./install.sh" >&2
  elif _have brew; then
    brew install llama.cpp
  elif _have apt-get; then
    echo "install.sh (llama.cpp): no apt package; build from source or use a release from" >&2
    echo "  https://github.com/ggml-org/llama.cpp/releases" >&2
  else
    echo "install.sh (llama.cpp): no supported package manager; install llama.cpp manually" >&2
    echo "  https://github.com/ggml-org/llama.cpp" >&2
  fi
  _llama_present || { echo "install.sh: llama.cpp install FAILED" >&2; exit 1; }
}

# Firewall: make sure ufw is installed, then allow the API + voice ports over TCP
# from the local network only (private ranges), never from the open internet.
# Override ranges: LLMSERVE_LAN_CIDRS="192.168.1.0/24 10.0.0.0/8"
# Ports 8081/8082 are always opened (voice is off by default but enabled later via /voice on).
LAN_CIDRS="${LLMSERVE_LAN_CIDRS:-10.0.0.0/8 172.16.0.0/12 192.168.0.0/16}"

_install_ufw() {
  _have ufw && return 0
  printf 'install.sh (firewall): ufw not found — installing\n'
  local sudo=""
  [[ $EUID -eq 0 ]] || sudo="sudo"
  if _have pacman; then
    $sudo pacman -S --needed --noconfirm ufw || true
  elif _have apt-get; then
    $sudo apt-get install -y ufw || true
  elif _have dnf; then
    $sudo dnf install -y ufw || true
  elif _have brew; then
    :  # macOS has its own firewall; nothing to install
  fi
  _have ufw || echo "install.sh (firewall): could not install ufw — install it manually (e.g. sudo pacman -S ufw)" >&2
}

_open_firewall() {
  local ports=() port cidr sudo="" rc=0
  port="$(ROOT="$ROOT" bash -c 'source "$ROOT/config.env" 2>/dev/null; echo "${PORT:-8080}"')"
  ports=("$port" 8081 8082)
  [[ $EUID -eq 0 ]] || sudo="sudo"

  # An already-running firewalld is respected (ufw on top of it would conflict).
  if ! _have ufw && _have firewall-cmd && $sudo firewall-cmd --state >/dev/null 2>&1; then
    for port in "${ports[@]}"; do
      for cidr in $LAN_CIDRS; do
        $sudo firewall-cmd --permanent \
          --add-rich-rule="rule family=ipv4 source address=$cidr port port=$port protocol=tcp accept" >/dev/null || rc=1
      done
      echo "install.sh (firewall): firewalld allowed ${port}/tcp from LAN"
    done
    $sudo firewall-cmd --reload >/dev/null
    return $rc
  fi

  _install_ufw
  _have ufw || return 1

  for port in "${ports[@]}"; do
    for cidr in $LAN_CIDRS; do
      if $sudo ufw allow from "$cidr" to any port "$port" proto tcp comment 'llmserve LAN' >/dev/null 2>&1; then
        :
      else
        echo "install.sh (firewall): FAILED to add ufw rule ${port}/tcp from $cidr (need sudo?)" >&2
        rc=1
      fi
    done
    echo "install.sh (firewall): ufw allows ${port}/tcp from: $LAN_CIDRS"
  done

  if $sudo ufw status 2>/dev/null | grep -qi '^Status: active'; then
    echo "install.sh (firewall): ufw is active — rules are live."
  else
    echo "install.sh (firewall): ufw is installed but INACTIVE, so nothing is blocked yet."
    echo "  The rules above are saved and apply once you enable it. To enable safely over SSH:"
    echo "    sudo ufw allow from 192.168.0.0/16 to any port 22 proto tcp && sudo ufw enable"
  fi
  return $rc
}

chmod +x "$ROOT/bin/llmserve" "$ROOT/install.sh" "$ROOT/lib/piper_http.py" 2>/dev/null || true
mkdir -p "$BIN_DIR" "$ROOT/models" "$ROOT/logs" "$ROOT/vendor"

# TUI front-end (Textual) lives in a local venv.
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then python3 -m venv "$ROOT/.venv"; fi
"$ROOT/.venv/bin/python" -c 'import textual' 2>/dev/null || "$ROOT/.venv/bin/python" -m pip install -q textual
mkdir -p -m 700 "$ROOT/state"
chmod 700 "$ROOT/state"
ln -sfn "$ROOT/bin/llmserve" "$BIN_DIR/llmserve"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo "Note: add to your shell rc if needed:"
    echo "  export PATH=\"$BIN_DIR:\$PATH\""
    ;;
esac

echo "Installed symlink: $BIN_DIR/llmserve -> $ROOT/bin/llmserve"
echo

if (( SKIP_LLAMA )); then
  echo "Skipping llama.cpp (--skip-llama)."
else
  _install_llama_cpp
fi
echo
if (( SKIP_FIREWALL )); then
  echo "Skipping firewall (--skip-firewall)."
else
  _open_firewall || echo "install.sh (firewall): finished with errors — see messages above" >&2
fi
echo

if (( SKIP_VOICE )); then
  echo "Skipping voice packages (--skip-voice)."
else
  _install_voice_all
  echo
fi

"$ROOT/bin/llmserve" doctor
echo
echo "Next:"
echo "  1. Put .gguf files in: $ROOT/models/  (not included — add your own)"
echo "  2. Run:  llmserve"
echo "     (pick a model, watch the console, Ctrl+C to stop)"
echo "  3. Voice (optional, OFF by default):"
echo "       at the menu type:  /voice on"
echo "       Whisper STT → :8081   Piper TTS → :8082"
echo "     (ports 8080-8082/tcp are allowed from the LAN by the firewall step)"
