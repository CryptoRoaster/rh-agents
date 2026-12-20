#!/bin/bash
# The kill switch of the continuous paper series: the runner's STOP file in the
# series' state directory. Stops the running window (its gate) and the
# controller; a new start stops at once until the file is removed by hand.
#
#   ops/paper-series/stop.sh <series-id>
set -euo pipefail
series=${1:?series id}
root=${SOLANA_PAPER_PILOT_ROOT:-$HOME/.local/share/rh-solana-intelligence}
mkdir -p -m 700 "$root/paper-series/$series/state"
touch "$root/paper-series/$series/state/STOP"
echo "STOP set: $root/paper-series/$series/state/STOP"
