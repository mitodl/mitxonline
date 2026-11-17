#!/usr/bin/env bash
# Usage: run_hubspot_tlc.sh /path/to/tla2tools.jar
set -u
JAR=${1:?path to tla2tools.jar}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'
for scen in "base:FALSE:FALSE" "resync:TRUE:FALSE" "drop:FALSE:TRUE"; do
  IFS=: read -r name rs dr <<<"$scen"
  for prop in InvRefundReflected InvEveryOrderHasDeal InvDealMatchesEnrollment \
              InvDealReflectsFulfilled InvNoStaleHsCert InvOneHsCert; do
    cfg="$tmp/$name-$prop.cfg"
    printf 'SPECIFICATION Spec\nINVARIANT TypeOK\nINVARIANT %s\nCONSTANTS\n HasBatchResync = %s\n CanDropTask = %s\n' "$prop" "$rs" "$dr" > "$cfg"
    echo "=== [$name] $prop"
    java -cp "$JAR" tlc2.TLC -deadlock -workers auto -config "$cfg" -metadir "$tmp/m" HubspotSync.tla 2>&1 | grep -v "$FILTER"
  done
done
