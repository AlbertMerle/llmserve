#!/usr/bin/env bash
# Update llmserve: compare local VERSION with the source's, then wipe the code
# and reinstall it. Your data is kept: models/, state/ (API key, selected
# model, compute mode), logs/, vendor/ (voice binaries), config.env, models.conf.
#
# Usage: ./update.sh [source] [--check] [--force] [-y]
#   source   git URL, local directory, or .tar.gz/.tgz path/URL
#            (default: $LLMSERVE_UPDATE_SOURCE, else the file ./.update-source)
#   --check  only report installed vs. available version
#   --force  reinstall even if versions match
#   -y       no confirmation prompt
set -euo pipefail
umask 077

# Run from a temp copy: this script deletes and replaces itself mid-run.
if [[ -z "${_LLMSERVE_UPDATE_COPY:-}" ]]; then
  _self="$(mktemp)"; cp "${BASH_SOURCE[0]}" "$_self"
  _LLMSERVE_UPDATE_COPY=1 _LLMSERVE_UPDATE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" \
    bash "$_self" "$@"; rc=$?; rm -f "$_self"; exit $rc
fi

ROOT="$_LLMSERVE_UPDATE_ROOT"
[[ -f "$ROOT/bin/llmserve" ]] || { echo "update: $ROOT is not an llmserve install" >&2; exit 1; }
SRC="${LLMSERVE_UPDATE_SOURCE:-}"
CHECK=0 FORCE=0 YES=0
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;; --force) FORCE=1 ;; -y|--yes) YES=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) SRC="$a" ;;
  esac
done
if [[ -z "$SRC" && -f "$ROOT/.update-source" ]]; then SRC="$(tr -d '\n' <"$ROOT/.update-source")"; fi
[[ -n "$SRC" ]] || { echo "update: no source. Run: ./update.sh <git-url|dir|tarball>  (remembered afterwards)" >&2; exit 1; }

# Kept across the wipe.
KEEP=(models state logs vendor .venv config.env models.conf opencode.json .update-source)
is_kept() { local k; for k in "${KEEP[@]}"; do [[ "$1" == "$k" ]] && return 0; done; return 1; }

# One update at a time.
exec 8>"$ROOT/.update.lock"
flock -n 8 || { echo "update: another update is running" >&2; exit 1; }

TMP="$(mktemp -d)"
NEW="$TMP/new"; BAK="$TMP/backup"; mkdir -p "$NEW" "$BAK"
trap 'rm -rf "$TMP"' EXIT
vkey() { printf '%s' "$1" | awk -F. '{printf "%05d%05d%05d", $1, $2, $3}'; }

echo "update: fetching $SRC"
if [[ -d "$SRC" ]]; then
  cp -a "$SRC"/. "$NEW"/
  rm -rf "$NEW/.git" "$NEW/.venv" "$NEW/models" "$NEW/state" "$NEW/logs" "$NEW/vendor"
elif [[ "$SRC" == *.tar.gz || "$SRC" == *.tgz ]]; then
  if [[ "$SRC" =~ ^https?:// ]]; then curl -fsSL "$SRC" -o "$TMP/src.tgz"; else cp "$SRC" "$TMP/src.tgz"; fi
  # Refuse absolute paths / .. members before extracting.
  if tar -tzf "$TMP/src.tgz" | grep -Eq '(^/|(^|/)\.\.(/|$))'; then
    echo "update: tarball has unsafe paths — refusing" >&2; exit 1
  fi
  tar -xzf "$TMP/src.tgz" -C "$NEW" --strip-components=1 --no-same-owner
else
  git clone -q --depth 1 -- "$SRC" "$NEW" || { echo "update: fetch failed" >&2; exit 1; }
  rm -rf "$NEW/.git"
fi
[[ -f "$NEW/bin/llmserve" && -f "$NEW/install.sh" && -f "$NEW/lib/common.sh" ]] \
  || { echo "update: source does not look like llmserve" >&2; exit 1; }
bash -n "$NEW/bin/llmserve" && bash -n "$NEW/lib/common.sh" && bash -n "$NEW/install.sh" \
  || { echo "update: new code fails syntax check — refusing" >&2; exit 1; }

OLD_V="$(cat "$ROOT/VERSION" 2>/dev/null || echo none)"
NEW_V="$(cat "$NEW/VERSION" 2>/dev/null || echo unknown)"
echo "update: installed=$OLD_V  available=$NEW_V"
semver='^[0-9]+\.[0-9]+\.[0-9]+$'
if [[ ! "$NEW_V" =~ $semver ]]; then
  echo "update: source VERSION '$NEW_V' is not X.Y.Z — refusing" >&2; exit 1
fi

if (( CHECK )); then
  [[ "$OLD_V" == "$NEW_V" ]] && echo "update: up to date" || echo "update: update available"
  exit 0
fi
if [[ "$OLD_V" =~ $semver && "$(vkey "$NEW_V")" < "$(vkey "$OLD_V")" ]] && (( ! FORCE )); then
  echo "update: source ($NEW_V) is OLDER than installed ($OLD_V) — use --force to downgrade" >&2; exit 1
fi
if [[ "$OLD_V" == "$NEW_V" ]] && (( ! FORCE )); then
  echo "update: already up to date (--force to reinstall anyway)"; exit 0
fi

if (( ! YES )); then
  read -rp "update: wipe code in $ROOT and reinstall $NEW_V? (models/state/config kept) [y/N] " ans
  [[ "$ans" =~ ^[Yy] ]] || { echo "update: cancelled"; exit 1; }
fi

# Stop a running server so no old code is in use.
"$ROOT/bin/llmserve" off 2>/dev/null || true

# Move old code aside (not delete) so any failure can roll back.
shopt -s dotglob nullglob
for p in "$ROOT"/*; do
  n="$(basename "$p")"
  is_kept "$n" || [[ "$n" == .update.lock ]] || mv "$p" "$BAK/"
done
rollback() {
  echo "update: FAILED — restoring previous version" >&2
  for p in "$ROOT"/*; do
    n="$(basename "$p")"
    is_kept "$n" || [[ "$n" == .update.lock ]] || rm -rf "$p"
  done
  for p in "$BAK"/*; do mv "$p" "$ROOT/"; done
  exit 1
}
trap 'rollback' ERR INT TERM HUP
for p in "$NEW"/*; do
  is_kept "$(basename "$p")" || cp -a "$p" "$ROOT/"
done
shopt -u dotglob nullglob

printf '%s\n' "$SRC" >"$ROOT/.update-source"
[[ -f "$ROOT/config.env"  ]] || cp "$NEW/config.env"  "$ROOT/"
[[ -f "$ROOT/models.conf" ]] || cp "$NEW/models.conf" "$ROOT/" 2>/dev/null || true
mkdir -p "$ROOT/models" "$ROOT/state" "$ROOT/logs"
chmod +x "$ROOT"/*.sh "$ROOT/bin/llmserve" 2>/dev/null || true

# TUI dependency, then the normal installer (PATH symlink; voice/firewall untouched).
[[ -x "$ROOT/.venv/bin/python" ]] || python3 -m venv "$ROOT/.venv"
if ! "$ROOT/.venv/bin/python" -m pip install -q --upgrade textual; then
  "$ROOT/.venv/bin/python" -c 'import textual' 2>/dev/null \
    || echo "update: warning — Textual unavailable (offline?); llmserve falls back to the legacy menu" >&2
fi
"$ROOT/install.sh" --skip-voice --skip-firewall >/dev/null
[[ -x "$ROOT/bin/llmserve" ]] && "$ROOT/bin/llmserve" help >/dev/null
trap - ERR INT TERM HUP

echo "update: done — $OLD_V → $(cat "$ROOT/VERSION" 2>/dev/null || echo unknown)"
