#!/usr/bin/env bash
# Usage: run_b2b_tlc.sh /path/to/tla2tools.jar
set -u
JAR=${1:?path to tla2tools.jar}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'
for scen in "core:FALSE:FALSE:FALSE" "leave:TRUE:FALSE:FALSE" "defer:FALSE:TRUE:FALSE" "react:FALSE:FALSE:TRUE"; do
  IFS=: read -r name leave defer react <<<"$scen"
  for kp in INVARIANT:InvNoFreeVerified INVARIANT:InvNoStaleContractAccess PROPERTY:ActNoLostEntitlement PROPERTY:ActNoLostRunEntitlement; do
    kind=${kp%%:*}; prop=${kp#*:}
    cfg="$tmp/$name-$prop.cfg"
    printf 'SPECIFICATION Spec\nINVARIANT TypeOK\n%s %s\nCONSTANTS\n CanLeave = %s\n HasDefer = %s\n HasReactivate = %s\n' "$kind" "$prop" "$leave" "$defer" "$react" > "$cfg"
    echo "=== [$name] $prop"
    java -cp "$JAR" tlc2.TLC -workers auto -config "$cfg" -metadir "$tmp/m" B2BContract.tla 2>&1 | grep -v "$FILTER"
  done
done
