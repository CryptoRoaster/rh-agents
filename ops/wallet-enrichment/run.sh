#!/bin/bash
# The controller in the foreground, for a supervisor that keeps the process
# (launchd via supervise.sh: com.rh-agents.wallet-operation.plist.template). Same environment
# as start.sh; the restart decision is supervise.sh's, not this script's.
#
#   ops/wallet-enrichment/run.sh <series-id> <env-file>
set -euo pipefail
series=${1:?series id}
envfile=${2:?env file}
repo=$(cd "$(dirname "$0")/../.." && pwd)
sha=$(git -C "$repo" rev-parse HEAD)
root=${SOLANA_WALLET_ENRICHMENT_ROOT:-$HOME/.local/share/rh-solana-intelligence}
mkdir -p -m 700 "$root/wallet-enrichment/$series"
cd "$repo/backend"
echo "=== run $series head=$sha $(date -u +%FT%TZ) ==="
exec /usr/bin/env -i HOME="$HOME" PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" \
  SOLANA_WALLET_ENRICHMENT_ROOT="$root" SOLANA_LIVE_CODE_SHA="$sha" \
  /bin/bash -c 'set -a; source "$0"; set +a; exec uv run --locked --offline python -m src.solana.wallets.enrichctl start --series-id "$1"' \
  "$envfile" "$series" < /dev/null
