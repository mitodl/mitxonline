#!/usr/bin/env bash
# Run the TLA+ models with TLC.
#
# Usage: run_tlc.sh [-s] /path/to/tla2tools.jar [model ...]
#
#   model    one or more of:
#            enrollment order b2b seats cert fp hubspot entitlement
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
MODELS=${*:-enrollment order b2b seats cert fp hubspot entitlement}

here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# TLC writes state and trace files into the working directory, so run it from
# a scratch copy to keep the repo clean.
cp "$here"/*.tla "$tmp"/
cd "$tmp" || exit 1

FILTER='^TLC2\|^Running\|^Parsing\|^Semantic\|^Starting\|^Computing\|^Finished\|^Implied\|^Progress\|^SANY\|^Linting\|^Warning\|^$\|^(Use'

# Sets: spec, tlc_flags, defaults, scenarios, props.
#   defaults:  every CONSTANT with its default ("Name=Value ..."); TLC needs
#              them all assigned, and a scenario only lists what it changes
#   scenarios: "name|Name=Value ..." (overrides of the defaults; values
#              contain no spaces)
#   props:     "I:Name" for an INVARIANT, "P:Name" for a temporal PROPERTY
#
# Two special tokens may appear in a scenario (entitlement model only):
#   SPECIFICATION=FairSpec  use that spec instead of Spec (adds fairness)
#   LIVE=1                  run only the Live* properties; other scenarios
#                           skip them
define_model() {
  tlc_flags=""
  case "$1" in
    enrollment)
      spec=Enrollment
      defaults="NoAuditRuns={} NoAuditProgs={} EdxCanFail=FALSE HasEdxReconcile=${RECONCILE:-FALSE} RespectOtherProgs=FALSE RedeliverDowngrade=FALSE NonAtomicRefund=FALSE SharedCourse=FALSE AnyOneEligible=FALSE"
      # nestedfix is the regression for the PR #4284 review comment: with runs
      # covered by another paid program also exempt, the program-refund
      # property must hold. The *fix scenarios turn that on alongside another
      # switch.
      scenarios=(
        "base|"
        "noaudit|NoAuditRuns={\"r3\"} NoAuditProgs={\"Q\"} EdxCanFail=TRUE"
        "nestedfix|RespectOtherProgs=TRUE"
        "redeliver|RedeliverDowngrade=TRUE"
        "redeliverfix|RespectOtherProgs=TRUE RedeliverDowngrade=TRUE"
        "nonatomic|NonAtomicRefund=TRUE"
        "nonatomicfix|RespectOtherProgs=TRUE NonAtomicRefund=TRUE"
        "shared|SharedCourse=TRUE"
        "sharedfix|RespectOtherProgs=TRUE SharedCourse=TRUE"
        "anyone|AnyOneEligible=TRUE"
      )
      props=(I:InvNoFreeVerifiedRun I:InvNoFreeVerifiedInEdx I:InvModeExists
             I:InvEdxMatchesLocal I:InvProgVerifiedBacked P:ActNoLostEntitlement
             P:ActNoUpgradeOfInactiveProgram P:ActProgramRefundKeepsOtherEntitlement
             P:ActRedeliveryNoLostEntitlement P:ActPaidProgramStaysVerified
             I:InvDeadRefundStrandsNothing)
      ;;
    order)
      spec=OrderRefundDefer
      defaults="HasReactivate=FALSE DeferDuringRefundWindow=FALSE DeferFromAuditAllowed=FALSE NoDefer=FALSE SecondOrder=FALSE MultiItem=FALSE NonAtomicFulfill=FALSE RedeliverTask=FALSE LateCancel=FALSE"
      # nodefer is the control for the scenarios after it: with deferral off,
      # every property passes, so a later violation comes from its own switch.
      scenarios=(
        "norace|"
        "race|DeferDuringRefundWindow=TRUE"
        "react|HasReactivate=TRUE"
        "auditdefer|DeferFromAuditAllowed=TRUE"
        "nodefer|NoDefer=TRUE"
        "repurchase|NoDefer=TRUE SecondOrder=TRUE"
        "redeliver|NoDefer=TRUE SecondOrder=TRUE RedeliverTask=TRUE"
        "multiitem|NoDefer=TRUE MultiItem=TRUE"
        "nonatomic-single|NoDefer=TRUE NonAtomicFulfill=TRUE"
        "nonatomic-multi|NoDefer=TRUE MultiItem=TRUE NonAtomicFulfill=TRUE"
        "cancel|NoDefer=TRUE LateCancel=TRUE"
      )
      props=(I:InvRefundLeavesNoVerified I:InvVerifiedIsPaid P:ActPaidSeatNotDowngraded
             P:ActRedeliveryKeepsPaidSeat I:InvNoStrandedPendingOrder
             I:InvCanceledOrderBacksNoSeat)
      ;;
    b2b)
      spec=B2BContract
      defaults="CanLeave=FALSE HasDefer=FALSE HasReactivate=FALSE TwoContracts=FALSE SharedRun=FALSE DateChange=FALSE LeaveSkipsInactive=FALSE ContractRefund=FALSE"
      scenarios=(
        "core|"
        "leave|CanLeave=TRUE"
        "defer|HasDefer=TRUE"
        "react|HasReactivate=TRUE"
        "two|TwoContracts=TRUE"
        "shared|TwoContracts=TRUE SharedRun=TRUE"
        "shared-leave|CanLeave=TRUE TwoContracts=TRUE SharedRun=TRUE"
        "dates|CanLeave=TRUE DateChange=TRUE LeaveSkipsInactive=TRUE"
        "dates-ctrl|CanLeave=TRUE DateChange=TRUE"
        "refund|ContractRefund=TRUE"
      )
      # ActContractOrderRefundKeepsEntitlement is only meaningful without
      # HasDefer, because a deferral also moves the order.
      props=(I:InvNoFreeVerified I:InvNoStaleContractAccess I:InvTaggedAccessHasMembership
             I:InvMemberImpliesInOrg I:InvNoAccessAfterContractEnd
             P:ActNoLostEntitlement P:ActNoLostRunEntitlement
             P:ActContractOrderRefundKeepsEntitlement)
      ;;
    seats)
      spec=B2BSeatsCodes
      tlc_flags="-deadlock"
      defaults="Managed=FALSE Paid=FALSE AtomicCheckout=TRUE CanChangeCap=FALSE CanUncap=FALSE CodeExpires=FALSE DatesChange=FALSE RemoveSkipsInactive=FALSE CanDeactivate=FALSE CanSwitchType=FALSE InitCap=2"
      # The uncap scenario is slow (about 100k states per property).
      scenarios=(
        "code|"
        "code-race|AtomicCheckout=FALSE"
        "code-cap|CanChangeCap=TRUE"
        "managed|Managed=TRUE"
        "managed-paid|Managed=TRUE Paid=TRUE"
        "code-paid|Paid=TRUE"
        "uncap|CanChangeCap=TRUE CanUncap=TRUE"
        "code-expiry|CodeExpires=TRUE"
        "code-expiry-paid|Paid=TRUE CodeExpires=TRUE"
        "dates|Managed=TRUE DatesChange=TRUE RemoveSkipsInactive=TRUE"
        "dates-ctrl|Managed=TRUE DatesChange=TRUE"
        "deactivate|Managed=TRUE CanDeactivate=TRUE"
        "switch-managed|Managed=TRUE CanSwitchType=TRUE"
        "switch-code|CanSwitchType=TRUE"
      )
      props=(I:InvWithinCap I:InvOneRedemptionPerCode I:InvCodeCountWithinCap
             I:InvNoReaddWithoutLogin P:ActNoGrantAfterExpiry
             I:InvNoSeatForInactive I:InvMembersInOrg P:ActNoGrantWithExpiredCode
             P:ActOneTimeCodeNotReused)
      ;;
    cert)
      spec=Certificates
      tlc_flags="-deadlock"
      defaults="HasAvailDate=FALSE SplitSync=FALSE Elective=FALSE HasDeferral=FALSE"
      scenarios=(
        "default|"
        "avail|HasAvailDate=TRUE"
        "split|SplitSync=TRUE"
        "elective|Elective=TRUE"
        "defer|HasDeferral=TRUE"
      )
      props=(I:InvCertImpliesVerified I:InvCertMatchesGrade I:InvRevokedNotReissued
             I:InvProgCertBacked I:InvProgCertNotOnRevokedCourseCert
             I:InvProgCertImpliesVerifiedProgram I:InvProgRevokedNotReissued
             P:ActRevokedNotDeleted I:InvLateVerifiedGetsCert P:ActNoCertFromStaleGrade
             I:InvDeferralKeepsProgramEligibility)
      ;;
    fp)
      spec=FlexiblePricing
      tlc_flags="-deadlock"
      defaults="CanRetireTier=FALSE CanAddRun=FALSE HasProgramReq=FALSE HasBasket=FALSE MultiItem=FALSE MaxExt=3"
      scenarios=(
        "noretire|"
        "retire|CanRetireTier=TRUE"
        "addrun|CanAddRun=TRUE"
        "program|HasProgramReq=TRUE"
        "programadd|CanAddRun=TRUE HasProgramReq=TRUE"
        "basket|HasBasket=TRUE"
        "multiitem|HasBasket=TRUE MultiItem=TRUE"
      )
      props=(I:InvApprovedGetsDiscount I:InvOneExternalDiscount
             I:InvExternalMatchesStatus P:ActDenyClearsDiscount
             I:InvNewRunCovered I:InvProgExternalMatchesStatus
             P:ActProgDenyClearsDiscount I:InvRefreshPicksCheapest
             I:InvRefreshAppliesFinaid)
      ;;
    hubspot)
      spec=HubspotSync
      tlc_flags="-deadlock"
      defaults="HasBatchResync=FALSE CanDropTask=FALSE DupTasks=FALSE SearchLag=FALSE CanFailLines=FALSE CanFailContact=FALSE HasContactSync=FALSE CanChangeEmail=FALSE CanDeleteUser=FALSE SyncOnChange=FALSE"
      scenarios=(
        "base|"
        "resync|HasBatchResync=TRUE"
        "drop|CanDropTask=TRUE"
        "dup|DupTasks=TRUE"
        "lag|SearchLag=TRUE"
        "duplag|DupTasks=TRUE SearchLag=TRUE"
        "failmid|CanFailLines=TRUE CanFailContact=TRUE"
        "contact|HasContactSync=TRUE CanChangeEmail=TRUE CanDeleteUser=TRUE"
        "synconchange|SyncOnChange=TRUE"
      )
      props=(I:InvRefundReflected I:InvEveryOrderHasDeal I:InvDealMatchesEnrollment
             I:InvDealReflectsFulfilled I:InvNoStaleHsCert I:InvOneHsCert
             I:InvOneHsDeal I:InvDealLineMatchesDeal I:InvDealAssociated
             I:InvOneContact I:InvContactEmailCurrent I:InvDeletedUserErased
             I:InvRefundReflectedEvenAfterB2B)
      ;;
    entitlement)
      spec=Entitlement
      tlc_flags="-deadlock"
      defaults="CanRepurchase=FALSE HasFlex=FALSE HasContract=FALSE CanLeave=FALSE HasDefer=FALSE CanEdxFail=FALSE HasEdxRetry=FALSE HasResync=FALSE SyncOnRefund=FALSE"
      # Safety scenarios use Spec. The liveness scenarios (LIVE=1) check the
      # Live* properties: they fail under plain Spec (stuttering) and hold
      # under FairSpec only when a retry job or resync exists.
      scenarios=(
        "base|"
        "repurchase|CanRepurchase=TRUE"
        "flex|CanRepurchase=TRUE HasFlex=TRUE"
        "contract|HasContract=TRUE"
        "contractleave|HasContract=TRUE CanLeave=TRUE"
        "defer|HasDefer=TRUE"
        "syncfix|SyncOnRefund=TRUE"
        "nofair|LIVE=1 SPECIFICATION=Spec CanEdxFail=TRUE HasEdxRetry=TRUE HasResync=TRUE"
        "fair-full|LIVE=1 SPECIFICATION=FairSpec CanEdxFail=TRUE HasEdxRetry=TRUE HasResync=TRUE"
        "fair-noretry-noresync|LIVE=1 SPECIFICATION=FairSpec CanEdxFail=TRUE"
        "fair-refundsync-only|LIVE=1 SPECIFICATION=FairSpec CanEdxFail=TRUE HasEdxRetry=TRUE SyncOnRefund=TRUE"
        "fair-defer|LIVE=1 SPECIFICATION=FairSpec HasDefer=TRUE CanEdxFail=TRUE HasEdxRetry=TRUE HasResync=TRUE"
      )
      props=(I:InvNoFreeVerified P:ActNoLostPaidSeat I:InvPurchaseMembershipEndsWithRefund
             I:InvCertBackedByPayment I:InvCertsWithinPayments I:InvHubOKWhenIdle
             P:LiveRefundDowngrades P:LiveQueueDrains P:LiveHubConverges
             P:LiveEdxConverges)
      ;;
    *)
      echo "unknown model: $1 (enrollment order b2b seats cert fp hubspot entitlement)" >&2
      return 1
      ;;
  esac
}

# merge_consts "<defaults>" "<overrides>": each default, replaced by the
# override of the same name when there is one.
merge_consts() {
  local d name v o out=""
  for d in $1; do
    name=${d%%=*}; v=$d
    for o in $2; do
      if [ "${o%%=*}" = "$name" ]; then v=$o; fi
    done
    out="$out $v"
  done
  echo "$out"
}

for model in $MODELS; do
  define_model "$model" || exit 1
  echo "##### $model ($spec.tla)"
  for scen in "${scenarios[@]}"; do
    name=${scen%%|*}
    specname=Spec; live=0; overrides=""
    for c in ${scen#*|}; do
      case $c in
        SPECIFICATION=*) specname=${c#SPECIFICATION=} ;;
        LIVE=*) live=${c#LIVE=} ;;
        *) overrides="$overrides $c" ;;
      esac
    done
    consts=$(merge_consts "$defaults" "$overrides")
    for kp in "${props[@]}"; do
      case ${kp%%:*} in I) kind=INVARIANT ;; *) kind=PROPERTY ;; esac
      prop=${kp#*:}
      # Live* properties belong to the LIVE scenarios, and only to them.
      case $prop in
        Live*) [ "$live" = 1 ] || continue ;;
        *) [ "$live" = 1 ] && continue ;;
      esac
      cfg="$tmp/$model-$name-$prop.cfg"
      {
        printf 'SPECIFICATION %s\nINVARIANT TypeOK\n%s %s\n' "$specname" "$kind" "$prop"
        if [ -n "${consts// /}" ]; then
          printf 'CONSTANTS\n'
          for c in $consts; do printf ' %s = %s\n' "${c%%=*}" "${c#*=}"; done
        fi
      } > "$cfg"
      out=$(java -cp "$JAR" tlc2.TLC $tlc_flags -workers auto -config "$cfg" \
              -metadir "$tmp/m" "$spec.tla" 2>&1)
      if [ "$SUMMARY" = 1 ]; then
        if grep -q "No error has been found" <<<"$out"; then result=ok
        elif grep -q "is violated\|was violated" <<<"$out"; then result=VIOLATED
        else result="ERROR (run without -s to see why)"; fi
        printf '%-12s %-22s %-42s %s\n' "$model" "[$name]" "$prop" "$result"
      else
        echo "=== [$name] $prop"
        grep -v "$FILTER" <<<"$out"
      fi
    done
  done
done
