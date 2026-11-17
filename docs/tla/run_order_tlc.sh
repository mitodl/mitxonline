#!/usr/bin/env bash
# Usage: run_order_tlc.sh /path/to/tla2tools.jar
set -u
JAR=${1:?path to tla2tools.jar}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'
for scen in "norace:FALSE:FALSE:FALSE" "race:FALSE:TRUE:FALSE" "react:TRUE:FALSE:FALSE" "auditdefer:FALSE:FALSE:TRUE"; do
  IFS=: read -r name re race da <<<"$scen"
  for prop in InvRefundLeavesNoVerified InvVerifiedIsPaid; do
    cfg="$tmp/$name-$prop.cfg"
    printf 'SPECIFICATION Spec\nINVARIANT TypeOK\nINVARIANT %s\nCONSTANTS\n HasReactivate = %s\n DeferDuringRefundWindow = %s\n DeferFromAuditAllowed = %s\n' "$prop" "$re" "$race" "$da" > "$cfg"
    echo "=== [$name] $prop"
    java -cp "$JAR" tlc2.TLC -workers auto -config "$cfg" -metadir "$tmp/m" OrderRefundDefer.tla 2>&1 | grep -v "$FILTER"
  done
done
