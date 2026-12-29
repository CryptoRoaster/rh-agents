#!/bin/bash
# The Market Intelligence evaluation in the foreground (RH-MARKET-INTELLIGENCE-
# SCREENER-01): its own process, beside the wallet controller and unknown to it.
#   serve.sh <env-file> [stop-file]
# It gets the wallet database and nothing else of the env file: no provider key.
# Without the operator's `service` activation it ends at once with exit 0; launchd
# then leaves it down (KeepAlive only after a failure). The market directory is
# asked only while the separate `directory` activation is in force.
set -euo pipefail
[[ $# -ge 1 && $# -le 2 ]] || { echo "usage: serve.sh <env-file> [stop-file]" >&2; exit 2; }
stop=${2:-$HOME/.local/share/rh-solana-intelligence/market-intelligence/STOP}
mkdir -p -m 700 "$(dirname "$stop")"
cd "$(dirname "$0")/../../backend"
exec /usr/bin/env -i HOME="$HOME" PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" \
  /bin/bash -c '
    set -a; source "$0"; set +a
    exec /usr/bin/env -i HOME="$HOME" PATH="$PATH" \
      SOLANA_WALLET_DATABASE_URL="$SOLANA_WALLET_DATABASE_URL" \
      uv run --locked --offline python -m src.markets.geckoterminal.solana_port serve --stop-file "$1"
  ' "$1" "$stop"
