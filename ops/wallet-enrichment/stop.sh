#!/bin/bash
# The kill switch of the continuous trade history enrichment: a STOP file in
# the series' state directory. The running window stops before its next
# request (its gate), the controller ends as STOPPED; a new start stops at
# once until the file is removed by hand. Revoking the series in the ledger
# (`enrichctl revoke`) ends it for good.
#
#   ops/wallet-enrichment/stop.sh <series-id>
set -euo pipefail
series=${1:?series id}
root=${SOLANA_WALLET_ENRICHMENT_ROOT:-$HOME/.local/share/rh-solana-intelligence}
mkdir -p -m 700 "$root/wallet-enrichment/$series"
touch "$root/wallet-enrichment/$series/STOP"
echo "STOP set: $root/wallet-enrichment/$series/STOP"
