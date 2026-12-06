#!/usr/bin/env bash
# Build llama.cpp with GGML_VULKAN for Intel/AMD iGPU and other Vulkan GPUs.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${LLAMACPP_SRC:-$HOME/llamacpp/llama.cpp}"
BUILD="${LLAMACPP_BUILD:-$SRC/build}"
JOBS="${LLAMACPP_BUILD_JOBS:-$(nproc)}"
CMAKE_EXTRA=(${LLAMACPP_CMAKE_EXTRA:-})

_have() { command -v "$1" >/dev/null 2>&1; }
_die() { printf 'build-llama-vulkan: %s\n' "$*" >&2; exit 1; }
_info() { printf 'build-llama-vulkan: %s\n' "$*"; }

[[ -d "$SRC" && -f "$SRC/CMakeLists.txt" ]] || _die "llama.cpp source not found at $SRC (set LLAMACPP_SRC)"

if _have pacman; then
  sudo pacman -S --needed --noconfirm cmake gcc base-devel \
    vulkan-icd-loader vulkan-intel vulkan-headers spirv-headers shaderc glslang 2>/dev/null \
    || _die "install Vulkan build deps (cmake, vulkan-headers, spirv-headers, shaderc)"
fi

_have cmake || _die "cmake not found"
_have glslc || _die "glslc not found (install shaderc)"

_info "source: $SRC"
_info "build:  $BUILD"

cmake -S "$SRC" -B "$BUILD" -DCMAKE_BUILD_TYPE=Release -DGGML_VULKAN=ON "${CMAKE_EXTRA[@]}"
cmake --build "$BUILD" -j"$JOBS" --target llama-server

BIN="$BUILD/bin/llama-server"
[[ -x "$BIN" ]] || _die "missing $BIN after build"

_info "built $BIN"
if "$BIN" --list-devices 2>/dev/null | grep -q 'Vulkan'; then
  _info "Vulkan devices:"
  "$BIN" --list-devices 2>/dev/null | sed -n '/Available devices/,/^$/p'
else
  _info "warning: binary built but --list-devices shows no Vulkan GPU (check vulkan-intel / drivers)"
fi

_info "set LLAMA_SERVER_BIN in config.env to: $BIN"
