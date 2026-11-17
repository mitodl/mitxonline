#!/usr/bin/env bash
# Run the TLA+ models with TLC.
#
# Usage: run_tlc.sh [-s] /path/to/tla2tools.jar [model ...]
#
#   model    one or more of: enrollment order b2b seats cert fp hubspot
#            (default: all)
#   -s       summary mode: print one ok / VIOLATED line per check instead of
#            the full counterexample traces
#
# Each property is checked in its own TLC run, so every distinct flaw gets its
# own shortest trace, and each model runs under several scenarios (constant
# settings). Set RECONCILE=TRUE to enable the edX retry job in `enrollment`.
#
# To add a check: add a property to the model's `props`, or a scenario to its
# `scenarios`. To add a model: add a case to `define_model`.
set -u

SUMMARY=0
if [ "${1:-}" = "-s" ]; then SUMMARY=1; shift; fi
JAR=${1:?usage: run_tlc.sh [-s] /path/to/tla2tools.jar [model ...]}
shift
MODELS=${*:-enrollment order b2b seats cert fp hubspot}

here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# TLC writes state and trace files into the working directory, so run it from
# a scratch copy to keep the repo clean.
cp "$here"/*.tla "$tmp"/
cd "$tmp" || exit 1

FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'

# Sets: spec, tlc_flags, scenarios, props.
#   scenarios: "name|Const=Value Const=Value ..." (values contain no spaces)
#   props:     "I:Name" for an INVARIANT, "P:Name" for a temporal PROPERTY
define_model() {
  tlc_flags=""
  case "$1" in
    enrollment)
      spec=Enrollment
      # nestedfix is the regression for the PR #4284 review comment: with runs
      # covered by another paid program also exempt, the program-refund
      # property must hold.
      scenarios=(
        "base|NoAuditRuns={} NoAuditProgs={} EdxCanFail=FALSE RespectOtherProgs=FALSE"
        "noaudit|NoAuditRuns={\"r3\"} NoAuditProgs={\"Q\"} EdxCanFail=TRUE RespectOtherProgs=FALSE"
        "nestedfix|NoAuditRuns={} NoAuditProgs={} EdxCanFail=FALSE RespectOtherProgs=TRUE"
      )
      extra="HasEdxReconcile=${RECONCILE:-FALSE}"
      props=(I:InvNoFreeVerifiedRun I:InvNoFreeVerifiedInEdx I:InvModeExists
             I:InvEdxMatchesLocal I:InvProgVerifiedBacked P:ActNoLostEntitlement
             P:ActNoUpgradeOfInactiveProgram P:ActProgramRefundKeepsOtherEntitlement)
      ;;
    order)
      spec=OrderRefundDefer
      scenarios=(
        "norace|HasReactivate=FALSE DeferDuringRefundWindow=FALSE DeferFromAuditAllowed=FALSE"
        "race|HasReactivate=FALSE DeferDuringRefundWindow=TRUE DeferFromAuditAllowed=FALSE"
        "react|HasReactivate=TRUE DeferDuringRefundWindow=FALSE DeferFromAuditAllowed=FALSE"
        "auditdefer|HasReactivate=FALSE DeferDuringRefundWindow=FALSE DeferFromAuditAllowed=TRUE"
      )
      extra=""
      props=(I:InvRefundLeavesNoVerified I:InvVerifiedIsPaid)
      ;;
    b2b)
      spec=B2BContract
      scenarios=(
        "core|CanLeave=FALSE HasDefer=FALSE HasReactivate=FALSE"
        "leave|CanLeave=TRUE HasDefer=FALSE HasReactivate=FALSE"
        "defer|CanLeave=FALSE HasDefer=TRUE HasReactivate=FALSE"
        "react|CanLeave=FALSE HasDefer=FALSE HasReactivate=TRUE"
      )
      extra=""
      props=(I:InvNoFreeVerified I:InvNoStaleContractAccess
             P:ActNoLostEntitlement P:ActNoLostRunEntitlement)
      ;;
    seats)
      spec=B2BSeatsCodes
      tlc_flags="-deadlock"
      scenarios=(
        "code|Managed=FALSE Paid=FALSE AtomicCheckout=TRUE CanChangeCap=FALSE"
        "code-race|Managed=FALSE Paid=FALSE AtomicCheckout=FALSE CanChangeCap=FALSE"
        "code-cap|Managed=FALSE Paid=FALSE AtomicCheckout=TRUE CanChangeCap=TRUE"
        "managed|Managed=TRUE Paid=FALSE AtomicCheckout=TRUE CanChangeCap=FALSE"
        "managed-paid|Managed=TRUE Paid=TRUE AtomicCheckout=TRUE CanChangeCap=FALSE"
        "code-paid|Managed=FALSE Paid=TRUE AtomicCheckout=TRUE CanChangeCap=FALSE"
      )
      extra="InitCap=2"
      props=(I:InvWithinCap I:InvOneRedemptionPerCode I:InvCodeCountWithinCap
             I:InvNoReaddWithoutLogin P:ActNoGrantAfterExpiry)
      ;;
    cert)
      spec=Certificates
      tlc_flags="-deadlock"
      scenarios=("default|")
      extra=""
      props=(I:InvCertImpliesVerified I:InvCertMatchesGrade I:InvRevokedNotReissued
             I:InvProgCertBacked I:InvProgCertNotOnRevokedCourseCert
             I:InvProgCertImpliesVerifiedProgram I:InvProgRevokedNotReissued
             P:ActRevokedNotDeleted)
      ;;
    fp)
      spec=FlexiblePricing
      tlc_flags="-deadlock"
      scenarios=("noretire|CanRetireTier=FALSE" "retire|CanRetireTier=TRUE")
      extra="MaxExt=3"
      props=(I:InvApprovedGetsDiscount I:InvOneExternalDiscount
             I:InvExternalMatchesStatus P:ActDenyClearsDiscount)
      ;;
    hubspot)
      spec=HubspotSync
      tlc_flags="-deadlock"
      scenarios=(
        "base|HasBatchResync=FALSE CanDropTask=FALSE"
        "resync|HasBatchResync=TRUE CanDropTask=FALSE"
        "drop|HasBatchResync=FALSE CanDropTask=TRUE"
      )
      extra=""
      props=(I:InvRefundReflected I:InvEveryOrderHasDeal I:InvDealMatchesEnrollment
             I:InvDealReflectsFulfilled I:InvNoStaleHsCert I:InvOneHsCert)
      ;;
    *)
      echo "unknown model: $1 (enrollment order b2b seats cert fp hubspot)" >&2
      return 1
      ;;
  esac
}

for model in $MODELS; do
  define_model "$model" || exit 1
  echo "##### $model ($spec.tla)"
  for scen in "${scenarios[@]}"; do
    name=${scen%%|*}
    consts="${scen#*|} $extra"
    for kp in "${props[@]}"; do
      case ${kp%%:*} in I) kind=INVARIANT ;; *) kind=PROPERTY ;; esac
      prop=${kp#*:}
      cfg="$tmp/$model-$name-$prop.cfg"
      {
        printf 'SPECIFICATION Spec\nINVARIANT TypeOK\n%s %s\n' "$kind" "$prop"
        if [ -n "${consts// /}" ]; then
          printf 'CONSTANTS\n'
          for c in $consts; do printf ' %s = %s\n' "${c%%=*}" "${c#*=}"; done
        fi
      } > "$cfg"
      out=$(java -cp "$JAR" tlc2.TLC $tlc_flags -workers auto -config "$cfg" \
              -metadir "$tmp/m" "$spec.tla" 2>&1)
      if [ "$SUMMARY" = 1 ]; then
        if grep -q "No error has been found" <<<"$out"; then result=ok
        elif grep -q "is violated" <<<"$out"; then result=VIOLATED
        else result="ERROR (run without -s to see why)"; fi
        printf '%-10s %-14s %-42s %s\n' "$model" "[$name]" "$prop" "$result"
      else
        echo "=== [$name] $prop"
        grep -v "$FILTER" <<<"$out"
      fi
    done
  done
done
