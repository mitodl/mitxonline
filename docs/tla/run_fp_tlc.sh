#!/usr/bin/env bash
# Usage: run_fp_tlc.sh /path/to/tla2tools.jar
set -u
JAR=${1:?path to tla2tools.jar}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'
for scen in "noretire:FALSE" "retire:TRUE"; do
  IFS=: read -r name rt <<<"$scen"
  for kp in INVARIANT:InvApprovedGetsDiscount INVARIANT:InvOneExternalDiscount \
            INVARIANT:InvExternalMatchesStatus PROPERTY:ActDenyClearsDiscount; do
    kind=${kp%%:*}; prop=${kp#*:}
    cfg="$tmp/$name-$prop.cfg"
    printf 'SPECIFICATION Spec\nINVARIANT TypeOK\n%s %s\nCONSTANTS\n CanRetireTier = %s\n MaxExt = 3\n' "$kind" "$prop" "$rt" > "$cfg"
    echo "=== [$name] $prop"
    java -cp "$JAR" tlc2.TLC -deadlock -workers auto -config "$cfg" -metadir "$tmp/m" FlexiblePricing.tla 2>&1 | grep -v "$FILTER"
  done
done
