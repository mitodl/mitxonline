#!/usr/bin/env bash
# Usage: run_seats_tlc.sh /path/to/tla2tools.jar
set -u
JAR=${1:?path to tla2tools.jar}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'
# name:Managed:Paid:AtomicCheckout:CanChangeCap
for scen in "code:FALSE:FALSE:TRUE:FALSE" "code-race:FALSE:FALSE:FALSE:FALSE" \
            "code-cap:FALSE:FALSE:TRUE:TRUE" "managed:TRUE:FALSE:TRUE:FALSE" \
            "managed-paid:TRUE:TRUE:TRUE:FALSE" "code-paid:FALSE:TRUE:TRUE:FALSE"; do
  IFS=: read -r name mg pd at cc <<<"$scen"
  for kp in INVARIANT:InvWithinCap INVARIANT:InvOneRedemptionPerCode INVARIANT:InvCodeCountWithinCap \
            INVARIANT:InvNoReaddWithoutLogin PROPERTY:ActNoGrantAfterExpiry; do
    kind=${kp%%:*}; prop=${kp#*:}
    cfg="$tmp/$name-$prop.cfg"
    printf 'SPECIFICATION Spec\nINVARIANT TypeOK\n%s %s\nCONSTANTS\n Managed = %s\n Paid = %s\n AtomicCheckout = %s\n CanChangeCap = %s\n InitCap = 2\n' "$kind" "$prop" "$mg" "$pd" "$at" "$cc" > "$cfg"
    echo "=== [$name] $prop"
    java -cp "$JAR" tlc2.TLC -deadlock -workers auto -config "$cfg" -metadir "$tmp/m" B2BSeatsCodes.tla 2>&1 | grep -v "$FILTER"
  done
done
