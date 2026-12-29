#!/bin/bash
# The passive signal observation in the foreground, for launchd
# (com.rh-agents.signal-intelligence):
#   run.sh <env-file> <stop-file>
# It gets the two database settings and nothing else of the env file: no provider
# key can reach it. Without an activation in the store it ends at once.
set -euo pipefail
[[ $# -eq 2 ]] || { echo "usage: run.sh <env-file> <stop-file>" >&2; exit 2; }
cd "$(dirname "$0")/../../backend"
exec /usr/bin/env -i HOME="$HOME" PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" \
  /bin/bash -c '
    set -a; source "$0"; set +a
    exec /usr/bin/env -i HOME="$HOME" PATH="$PATH" \
      SOLANA_WALLET_DATABASE_URL="$SOLANA_WALLET_DATABASE_URL" \
      SOLANA_SIGNAL_DATABASE_URL="$SOLANA_SIGNAL_DATABASE_URL" \
      uv run --locked --offline python -m src.solana.signals serve --stop-file "$1"
  ' "$1" "$2"
