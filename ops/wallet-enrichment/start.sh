#!/bin/bash
# Start the continuous trade history enrichment controller detached from the
# shell and any Claude session (RH-WALLET-CONTINUOUS-ENRICHMENT-01). macOS and
# Linux.
#
#   ops/wallet-enrichment/start.sh <series-id> <env-file> [--acknowledge-error]
#
# <env-file>: the wallet pilot environment (SOLANA_WALLET_DATABASE_URL,
# SOLANA_BUDGET_DATABASE_URL, SOLANA_BUDGET_LEDGER_ID, ...; no secrets in it).
# The controller runs the code of this checkout, which must be the commit the
# series is bound to (clean tree). It is started once: nothing restarts it
# after a stop or an error. Kill switch: ops/wallet-enrichment/stop.sh.
set -euo pipefail
series=${1:?series id}
envfile=${2:?env file}
shift 2
repo=$(cd "$(dirname "$0")/../.." && pwd)
sha=$(git -C "$repo" rev-parse HEAD)
root=${SOLANA_WALLET_ENRICHMENT_ROOT:-$HOME/.local/share/rh-solana-intelligence}
dir=$root/wallet-enrichment/$series
mkdir -p -m 700 "$dir"
log=$dir/controller.log
echo "=== start $series head=$sha $(date -u +%FT%TZ) ===" >> "$log"
cd "$repo/backend"
# A new session (setsid), stdin closed: closing the terminal or ending the
# Claude session does not end the controller.
nohup /usr/bin/perl -MPOSIX -e 'my $p=fork(); die "fork: $!" unless defined $p; exit 0 if $p; POSIX::setsid() or die "setsid: $!"; exec @ARGV or die "exec: $!"' \
  /usr/bin/env -i HOME="$HOME" PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" \
  SOLANA_WALLET_ENRICHMENT_ROOT="$root" SOLANA_LIVE_CODE_SHA="$sha" \
  /bin/bash -c 'set -a; source "$0"; set +a; exec uv run --locked --offline python -m src.solana.wallets.enrichctl start --series-id "$1" "${@:2}"' \
  "$envfile" "$series" "$@" >> "$log" 2>&1 < /dev/null &
sleep 3
cat "$dir/status.json" 2>/dev/null || tail -5 "$log"
