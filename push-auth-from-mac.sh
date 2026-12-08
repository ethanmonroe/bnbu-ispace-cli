#!/usr/bin/env bash
set -euo pipefail

# Push authenticated MoodleSession cookie (zero password!) from Mac to local config or remote US VPS via SSH.
# Respects browser security boundaries: reads from macOS clipboard (--clipboard) or hidden prompt (--prompt).
# Accepts either raw MoodleSession value, "MoodleSession=...", or a full "Copy as cURL" snippet from DevTools.
#
# Usage:
#   ./push-auth-from-mac.sh --clipboard --local [--gen-ical]
#   ./push-auth-from-mac.sh --clipboard --ssh user@us-vps [--gen-ical]
#   ./push-auth-from-mac.sh --prompt --ssh user@us-vps [--gen-ical]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="prompt"
TARGET="local"
SSH_HOST=""
GEN_ICAL=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --clipboard|-c)
      MODE="clipboard"
      shift
      ;;
    --prompt|-p)
      MODE="prompt"
      shift
      ;;
    --local)
      TARGET="local"
      shift
      ;;
    --ssh)
      TARGET="ssh"
      SSH_HOST="${2:-}"
      shift 2
      ;;
    --gen-ical)
      GEN_ICAL=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage:
  ./push-auth-from-mac.sh --clipboard --local [--gen-ical]
  ./push-auth-from-mac.sh --clipboard --ssh <user@vps> [--gen-ical]
  ./push-auth-from-mac.sh --prompt --ssh <user@vps> [--gen-ical]

How to get MoodleSession in 3 seconds (no password needed):
  1. Log into https://ispace.bnbu.edu.cn/ in your browser.
  2. Open DevTools (Cmd+Option+I) -> Application -> Cookies -> https://ispace.bnbu.edu.cn
     Copy the Value of `MoodleSession` (or right-click any iSpace request in Network -> Copy as cURL).
  3. Run this script with --clipboard (or --prompt). It pipes over stdin (never in shell history).
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

RAW_INPUT=""
if [[ "$MODE" == "clipboard" ]]; then
  if ! command -v pbpaste >/dev/null 2>&1; then
    echo "pbpaste not found (macOS only). Use --prompt instead." >&2
    exit 1
  fi
  RAW_INPUT="$(pbpaste)"
else
  read -r -s -p "Paste MoodleSession value (or Cookie header, hidden): " RAW_INPUT
  echo ""
fi

PAYLOAD="$(python3 -c '
import json, re, sys
raw = sys.stdin.read().strip()
m = re.search(r"MoodleSession=([^;\s\"\x27]+)", raw)
val = m.group(1) if m else raw.strip().strip("\"\x27")
if not val or len(val) < 10 or any(c.isspace() for c in val):
    sys.stderr.write("ERROR: Could not extract a valid MoodleSession value.\n")
    sys.exit(1)
print(json.dumps({"moodle_session": val}))
' <<< "$RAW_INPUT")"

if [[ "$TARGET" == "local" ]]; then
  printf '%s' "$PAYLOAD" | python3 "$SCRIPT_DIR/ispace.py" auth import
  if [[ "$GEN_ICAL" -eq 1 ]]; then
    python3 "$SCRIPT_DIR/ispace.py" auth gen-ical
  fi
  python3 "$SCRIPT_DIR/ispace.py" status
elif [[ "$TARGET" == "ssh" ]]; then
  if [[ -z "$SSH_HOST" ]]; then
    echo "Missing host after --ssh" >&2
    exit 1
  fi
  printf '%s' "$PAYLOAD" | ssh "$SSH_HOST" '~/.local/bin/ispace auth import'
  if [[ "$GEN_ICAL" -eq 1 ]]; then
    ssh "$SSH_HOST" '~/.local/bin/ispace auth gen-ical'
  fi
  ssh "$SSH_HOST" '~/.local/bin/ispace status'
fi
