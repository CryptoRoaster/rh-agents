#!/bin/bash
# launchd entry of the wallet memory's dedicated PostgreSQL instance
# (com.rh-agents.pg-intelligence, RH-WALLET-INTELLIGENCE-OPTIMIZATION-02).
#
# If a postmaster already runs on this data directory (started by hand before
# the agent was installed), it is left alone and this exits 0: launchd does not
# restart (KeepAlive SuccessfulExit=false) and the agent takes over at the next
# boot. Otherwise postgres runs in the foreground under launchd: a crash (a
# non-zero end) is restarted after ThrottleInterval, PostgreSQL's own WAL
# recovery applies; launchd's SIGTERM at shutdown is a smart shutdown (exit 0,
# no restart).
#
#   ops/wallet-enrichment/pg-run.sh <pg-bin-dir> <pg-data-dir>
set -uo pipefail
pgbin=${1:?postgres bin directory}
pgdata=${2:?postgres data directory}
if "$pgbin/pg_ctl" -D "$pgdata" status >/dev/null 2>&1; then
  echo "$(date -u +%FT%TZ) postmaster already running on $pgdata (not started by launchd): left alone"
  exit 0
fi
echo "$(date -u +%FT%TZ) starting postgres -D $pgdata"
exec "$pgbin/postgres" -D "$pgdata"
