#!/usr/bin/env bash
# Usage: run_cert_tlc.sh /path/to/tla2tools.jar
set -u
JAR=${1:?path to tla2tools.jar}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'
for kp in INVARIANT:InvCertImpliesVerified INVARIANT:InvCertMatchesGrade INVARIANT:InvRevokedNotReissued \
          INVARIANT:InvProgCertBacked INVARIANT:InvProgCertNotOnRevokedCourseCert \
          INVARIANT:InvProgCertImpliesVerifiedProgram \
          INVARIANT:InvProgRevokedNotReissued PROPERTY:ActRevokedNotDeleted; do
  kind=${kp%%:*}; prop=${kp#*:}
  cfg="$tmp/$prop.cfg"
  printf 'SPECIFICATION Spec\nINVARIANT TypeOK\n%s %s\n' "$kind" "$prop" > "$cfg"
  echo "=== $prop"
  java -cp "$JAR" tlc2.TLC -deadlock -workers auto -config "$cfg" -metadir "$tmp/m" Certificates.tla 2>&1 | grep -v "$FILTER"
done
