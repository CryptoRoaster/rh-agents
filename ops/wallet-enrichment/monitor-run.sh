#!/bin/bash
# The wallet monitor in the foreground, for launchd (com.rh-agents.wallet-monitor):
#   monitor-run.sh <series> <env-file>
# It gets the database settings and nothing else of the env file: no provider key.
set -euo pipefail
[[ $# -eq 2 ]] || { echo "usage: monitor-run.sh <series> <env-file>" >&2; exit 2; }
cd "$(dirname "$0")/../../backend"
exec /usr/bin/env -i HOME="$HOME" PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" \
  /bin/bash -c '
    set -a; source "$0"; set +a
    exec /usr/bin/env -i HOME="$HOME" PATH="$PATH" \
      SOLANA_WALLET_DATABASE_URL="$SOLANA_WALLET_DATABASE_URL" \
      SOLANA_BUDGET_DATABASE_URL="$SOLANA_BUDGET_DATABASE_URL" \
      ${SOLANA_WALLET_ENRICHMENT_ROOT:+SOLANA_WALLET_ENRICHMENT_ROOT="$SOLANA_WALLET_ENRICHMENT_ROOT"} \
      uv run --locked --offline python -m src.solana.wallets.monitor.run run --series-id "$1"
  ' "$2" "$1"
