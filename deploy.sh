#!/usr/bin/env bash
# Push code only (a few hundred KB) to another machine over SSH.
# Skips vendor/, models/, state/, logs/ — those are huge or machine-specific.
# Usage: ./deploy.sh user@host [remote_dir] [--install]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${1:?usage: ./deploy.sh user@host [remote_dir] [--install]}"
DEST="${2:-llmserve}"
[[ "$DEST" == --install ]] && DEST=llmserve
rsync -az --info=stats1,progress2 \
  --exclude vendor/ --exclude models/ --exclude state/ --exclude logs/ \
  --exclude 'models.conf' --exclude opencode.json --exclude '*.gguf' \
  "$ROOT/" "$TARGET:$DEST/"
echo "Synced to $TARGET:$DEST (models.conf kept as-is on the remote)"
if [[ " $* " == *" --install "* ]]; then
  ssh -t "$TARGET" "cd '$DEST' && ./install.sh"
fi
