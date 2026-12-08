#!/usr/bin/env bash
set -euo pipefail

# Install ispace-cli on Linux VPS or macOS (zero external dependencies)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${ISPACE_BIN_DIR:-$HOME/.local/bin}"
SETUP_CRON=0
WEBHOOK_URL=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --setup-cron)
      SETUP_CRON=1
      shift
      ;;
    --webhook)
      WEBHOOK_URL="${2:-}"
      shift 2
      ;;
    --bin-dir)
      BIN_DIR="${2:-}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: ./install.sh [--setup-cron] [--webhook URL] [--bin-dir DIR]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

chmod +x "$SCRIPT_DIR/ispace.py" "$SCRIPT_DIR/install.sh" "$SCRIPT_DIR/push-auth-from-mac.sh"
mkdir -p "$BIN_DIR"
ln -sf "$SCRIPT_DIR/ispace.py" "$BIN_DIR/ispace"

echo "Installed: $BIN_DIR/ispace -> $SCRIPT_DIR/ispace.py"
if ! echo ":$PATH:" | grep -q ":$BIN_DIR:"; then
  echo "NOTE: $BIN_DIR is not in your PATH. Add: export PATH=\"$BIN_DIR:\$PATH\""
fi

if [[ "$SETUP_CRON" -eq 1 ]]; then
  CRON_CMD="$BIN_DIR/ispace keepalive --quiet"
  if [[ -n "$WEBHOOK_URL" ]]; then
    CRON_CMD="$CRON_CMD --webhook '$WEBHOOK_URL'"
  fi
  CRON_LINE="*/30 * * * * $CRON_CMD # ispace-cli-keepalive"
  EXISTING="$(crontab -l 2>/dev/null || true)"
  FILTERED="$(printf '%s\n' "$EXISTING" | grep -v '# ispace-cli-keepalive' || true)"
  {
    [[ -n "$FILTERED" ]] && printf '%s\n' "$FILTERED"
    printf '%s\n' "$CRON_LINE"
  } | crontab -
  echo "Registered 30-minute keepalive cron job:"
  echo "  $CRON_LINE"
fi
