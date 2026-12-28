#!/bin/bash
# The launchd agent of the independent wallet monitor (nothing runs without the
# operator calling it; it never touches the controller or a database):
#
#   monitor.sh render    <runtime-repo> <series> <env-file> <out-dir>
#   monitor.sh install   <runtime-repo> <series> <env-file> --confirm-install
#   monitor.sh status    <series>
#   monitor.sh uninstall --confirm-uninstall
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
launchctl=${LAUNCHCTL:-/bin/launchctl}
plutil=${PLUTIL:-/usr/bin/plutil}
agents=${AGENTS_DIR:-$HOME/Library/LaunchAgents}
root=${SOLANA_WALLET_ENRICHMENT_ROOT:-$HOME/.local/share/rh-solana-intelligence}
logs=${LOG_DIR:-$root/logs}
domain="gui/$(id -u)"
label=com.rh-agents.wallet-monitor

die() { echo "REFUSED: $*" >&2; exit 2; }
loaded() { "$launchctl" print "$domain/$label" >/dev/null 2>&1; }

render() {  # <repo> <series> <env> <out-dir>
  mkdir -p "$4" "$logs"
  sed -e "s#__REPO__#$1#g" -e "s#__SERIES__#$2#g" -e "s#__ENV__#$3#g" \
      -e "s#__LOG__#$logs/wallet-monitor-launchd.log#g" \
      "$here/$label.plist.template" >"$4/$label.plist"
  if [[ -x "$plutil" ]]; then
    "$plutil" -lint "$4/$label.plist" >/dev/null
  else
    python3 -I -c 'import sys, xml.dom.minidom as m; m.parse(sys.argv[1])' "$4/$label.plist" \
      || die "PLIST_NOT_WELL_FORMED"
  fi
  if grep -q "__[A-Z]*__" "$4/$label.plist"; then die "PLACEHOLDER_LEFT"; fi
}

case "${1:-}" in
  render)
    [[ $# -eq 5 ]] || die "usage: render <runtime-repo> <series> <env-file> <out-dir>"
    render "$2" "$3" "$4" "$5"
    echo "rendered: $5/$label.plist"
    ;;
  install)
    [[ $# -eq 5 && $5 == --confirm-install ]] || die "usage: install <runtime-repo> <series> <env-file> --confirm-install"
    [[ -f "$2/ops/wallet-enrichment/monitor-run.sh" ]] || die "NOT_A_RUNTIME_CHECKOUT"
    [[ -z "$(git -C "$2" status --porcelain)" ]] || die "RUNTIME_CHECKOUT_NOT_CLEAN"
    [[ -f "$4" ]] || die "ENV_FILE_MISSING"
    [[ $(stat -f %Lp "$4") == 600 ]] || die "ENV_FILE_NOT_PRIVATE (chmod 600)"
    staged=$(mktemp -d)
    trap 'rm -rf "$staged"' EXIT
    render "$2" "$3" "$4" "$staged"
    if loaded && cmp -s "$staged/$label.plist" "$agents/$label.plist"; then
      echo "$label: KEPT (loaded with the same definition, not restarted)"
      exit 0
    fi
    if loaded; then
      "$launchctl" bootout "$domain/$label" 2>/dev/null || true
      for _ in $(seq 50); do loaded || break; sleep 0.2; done
      if loaded; then die "STILL_LOADED:$label"; fi
    fi
    mkdir -p "$agents"
    cp "$staged/$label.plist" "$agents/.$label.plist.new"
    mv "$agents/.$label.plist.new" "$agents/$label.plist"
    "$launchctl" bootstrap "$domain" "$agents/$label.plist"
    echo "$label: INSTALLED (runtime $(git -C "$2" rev-parse HEAD))"
    ;;
  status)
    [[ $# -eq 2 ]] || die "usage: status <series>"
    if loaded; then echo "$label: LOADED"; else echo "$label: NOT_LOADED"; fi
    state="$root/wallet-monitor/$2/state.json"
    if [[ -f "$state" ]]; then
      python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); print("last pass:", d["at"], d["overall"], "transport", d["transport"])' "$state"
    fi
    ;;
  uninstall)
    [[ ${2:-} == --confirm-uninstall ]] || die "usage: uninstall --confirm-uninstall"
    "$launchctl" bootout "$domain/$label" 2>/dev/null || echo "$label: not loaded"
    rm -f "$agents/$label.plist"
    echo "uninstalled $label (its state and outbox stay)"
    ;;
  *) die "usage: monitor.sh render|install|status|uninstall ..." ;;
esac
