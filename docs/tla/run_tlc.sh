#!/usr/bin/env bash
# Usage: run_tlc.sh /path/to/tla2tools.jar
# Checks each property separately so every distinct flaw gets its own trace.
set -u
JAR=${1:?path to tla2tools.jar}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$'
# name:NoAuditRuns:NoAuditProgs:EdxCanFail:RespectOtherProgs
# nestedfix is the regression for PR #4284's review comment: with the run check
# also exempting runs covered by another paid program, A3 must hold.
for scen in "base:{}:{}:FALSE:FALSE" "noaudit:{\"r3\"}:{\"Q\"}:TRUE:FALSE" "nestedfix:{}:{}:FALSE:TRUE"; do
  IFS=: read -r name nar nap fail respect <<<"$scen"
  for kind_prop in INVARIANT:InvNoFreeVerifiedRun INVARIANT:InvNoFreeVerifiedInEdx \
                   INVARIANT:InvModeExists INVARIANT:InvEdxMatchesLocal \
                   INVARIANT:InvProgVerifiedBacked PROPERTY:ActNoLostEntitlement \
                   PROPERTY:ActNoUpgradeOfInactiveProgram PROPERTY:ActProgramRefundKeepsOtherEntitlement; do
    kind=${kind_prop%%:*}; prop=${kind_prop#*:}
    cfg="$tmp/$name-$prop.cfg"
    printf 'SPECIFICATION Spec\nINVARIANT TypeOK\n%s %s\nCONSTANTS\n NoAuditRuns = %s\n NoAuditProgs = %s\n EdxCanFail = %s\n HasEdxReconcile = %s\n RespectOtherProgs = %s\n' \
      "$kind" "$prop" "$nar" "$nap" "$fail" "${RECONCILE:-FALSE}" "$respect" > "$cfg"
    echo "=== [$name] $prop"
    java -cp "$JAR" tlc2.TLC -workers auto -config "$cfg" -metadir "$tmp/m" Enrollment.tla 2>&1 | grep -v "$FILTER"
  done
done
