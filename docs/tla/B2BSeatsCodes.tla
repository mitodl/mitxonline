--------------------------- MODULE B2BSeatsCodes ---------------------------
(***************************************************************************)
(* Seat limits, enrollment codes and contract dates for ONE B2B contract.  *)
(*                                                                         *)
(* Code facts (b2b/api.py, b2b/views/v0/__init__.py, b2b/models.py,        *)
(* ecommerce/models.py):                                                   *)
(*  - Seats = max_learners, counted as the contract's members.             *)
(*  - Code contracts: AttachContractApi checks single-use, dates and       *)
(*    is_full() under lock_contract_for_code_assignment, then adds the     *)
(*    member. Members of code contracts are never removed by org sync.     *)
(*  - Managed contracts: members come from SSO login through              *)
(*    OrganizationPage.add_user_contracts / reconcile_all_user_contracts,  *)
(*    which never call is_full(). Org sync removes them on SSO removal.    *)
(*  - Enrollment codes: _get_or_create_contract_discount picks a code with *)
(*    no FULFILLED/REFUNDED/PARTIALLY_REFUNDED redemption, else CREATES    *)
(*    one. Eligibility (eligibility_for) only rejects a one-time code with *)
(*    a FULFILLED redemption, so a refunded code is valid again.           *)
(*  - Only basket-level locking guards checkout; the contract lock is held *)
(*    around code SELECTION only, not until redemption.                    *)
(*  - ContractPage.active_objects / related managers filter on active and  *)
(*    dates; _link_b2b_course_run_contracts (order fulfilment) does not,   *)
(*    and re-adds org/contract membership if it is missing.                *)
(*                                                                         *)
(* Optional scenarios (all default to FALSE = behaviour above):            *)
(*  CanUncap      max_learners may become 0 (unlimited). Codes created     *)
(*                while uncapped are UNLIMITED (multi-use) codes; capping  *)
(*                again turns every code back into a ONE_TIME code         *)
(*                (_handle_limited_seats / _handle_unlimited_seats).       *)
(*  CodeExpires   a code has its own expiry, separate from the contract's  *)
(*                dates. AttachContractApi and eligibility_for check it;   *)
(*                order fulfilment does not.                               *)
(*  DatesChange   the contract's dates may move in any direction, with     *)
(*                members present; no code reacts to a date change.        *)
(*  RemoveSkipsInactive  remove_user_contracts reads organization.contracts*)
(*                (a date-filtering related manager), so org-leave only    *)
(*                drops memberships while the contract is currently valid. *)
(*  CanDeactivate users may be deactivated (SCIM / admin); nothing in the  *)
(*                b2b code reacts (reconcile_all_user_contracts docstring).*)
(*  CanSwitchType membership_type may change between managed and code with *)
(*                members present. Code attach / paid orders add org       *)
(*                membership with keep_until_seen, which org sync honours; *)
(*                reconcile_all_user_contracts may run on managed.         *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Managed,        \* TRUE: SSO-managed membership; FALSE: code-attached membership
    Paid,           \* TRUE: enrollment has a price, the order can be fulfilled later
    AtomicCheckout, \* TRUE: validity is re-checked at the moment of redemption
    CanChangeCap,   \* an admin may change max_learners
    CanUncap,       \* max_learners may be set to 0 (unlimited, multi-use codes)
    CodeExpires,    \* codes expire independently of the contract
    DatesChange,    \* contract dates may move in any direction
    RemoveSkipsInactive, \* org-leave only removes memberships of valid contracts
    CanDeactivate,  \* users may be deactivated without any membership change
    CanSwitchType,  \* membership_type may switch managed <-> code
    InitCap

Users == {"u1", "u2", "u3"}
Codes == {"k1", "k2", "k3", "k4"}
Idx   == [k \in Codes |-> CASE k = "k1" -> 1 [] k = "k2" -> 2 [] k = "k3" -> 3 [] OTHER -> 4]

VARIABLES
    phase,      \* "pre" | "active" | "expired"   (contract dates)
    cap,        \* max_learners
    members,    \* users in the contract (UserB2BContract)
    orgIn,      \* users in the contract's organization
    removed,    \* users removed from the org by sync and not seen again
    exists,     \* enrollment codes that exist
    attachedBy, \* [Codes -> Users \cup {"none"}]  single-use attach redemption
    redeems,    \* [Codes -> SUBSET Users]  FULFILLED order redemptions
    refundedR,  \* [Codes -> SUBSET Users]  REFUNDED order redemptions
    basket,     \* [Users -> Codes \cup {"none"}]
    validated,  \* [Users -> BOOLEAN]  validity already checked for this basket
    enrolled,   \* [Users -> {"none", "verified"}]
    mtype,      \* "managed" | "code"   (membership_type)
    ctype,      \* [Codes -> {"one", "unl"}]  ONE_TIME or UNLIMITED redemption type
    live,       \* codes inside their own activation/expiry window
    inactive,   \* deactivated users
    keep        \* users whose org membership has keep_until_seen set

vars == <<phase, cap, members, orgIn, removed, exists, attachedBy, redeems,
          refundedR, basket, validated, enrolled, mtype, ctype, live, inactive, keep>>

new5 == <<mtype, ctype, live, inactive, keep>>

Init ==
    /\ phase = "pre" /\ cap = InitCap
    /\ members = {} /\ orgIn = {} /\ removed = {}
    /\ exists = {k \in Codes : Idx[k] <= InitCap}
    /\ attachedBy = [k \in Codes |-> "none"]
    /\ redeems = [k \in Codes |-> {}] /\ refundedR = [k \in Codes |-> {}]
    /\ basket = [u \in Users |-> "none"] /\ validated = [u \in Users |-> FALSE]
    /\ enrolled = [u \in Users |-> "none"]
    /\ mtype = IF Managed THEN "managed" ELSE "code"
    /\ ctype = [k \in Codes |-> "one"] /\ live = Codes
    /\ inactive = {} /\ keep = {}

Tick ==
    /\ phase # "expired"
    /\ phase' = IF phase = "pre" THEN "active" ELSE "expired"
    /\ UNCHANGED <<cap, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled, new5>>

\* An admin edits the contract's start/end dates; members are untouched.
SetPhase(p) ==
    /\ DatesChange /\ p # phase /\ phase' = p
    /\ UNCHANGED <<cap, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled, new5>>

\* ensure_enrollment_codes_exist: a positive cap makes every code ONE_TIME
\* (_handle_limited_seats); an unlimited cap turns the code into UNLIMITED only
\* when exactly one exists (_handle_unlimited_seats skips with a warning otherwise).
SetCap(n) ==
    /\ CanChangeCap /\ n \in (IF CanUncap THEN 0..3 ELSE 1..3) /\ n # cap /\ cap' = n
    /\ ctype' = IF n > 0 THEN [k \in Codes |-> "one"]
                 ELSE IF Cardinality(exists) = 1
                        THEN [k \in Codes |-> IF k \in exists THEN "unl" ELSE ctype[k]]
                        ELSE ctype
    /\ UNCHANGED <<phase, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled, mtype, live, inactive, keep>>

\* A code passes its own expiry date (AttachContractApi and eligibility_for check it).
ExpireCode(k) ==
    /\ CodeExpires /\ k \in live /\ live' = live \ {k}
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled, mtype, ctype, inactive, keep>>

\* A user is deactivated (SCIM / admin). No b2b code reacts.
Deactivate(u) ==
    /\ CanDeactivate /\ u \notin inactive /\ inactive' = inactive \cup {u}
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled, mtype, ctype, live, keep>>

\* Admin changes membership_type with members present; nothing else changes.
Switch(t) ==
    /\ CanSwitchType /\ t # mtype /\ mtype' = t
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled, ctype, live, inactive, keep>>

(* ------------------------------ membership ----------------------------- *)

\* AttachContractApi: code valid (own window) and either unused or UNLIMITED,
\* contract active, seat free; under lock. Adds org membership with keep_until_seen.
Attach(u, k) ==
    /\ mtype = "code" /\ phase = "active" /\ u \notin inactive
    /\ u \notin members /\ k \in exists /\ k \in live
    /\ (attachedBy[k] = "none" \/ ctype[k] = "unl")
    /\ (cap = 0 \/ Cardinality(members) < cap)
    /\ members' = members \cup {u}
    /\ attachedBy' = [attachedBy EXCEPT ![k] = u]
    /\ orgIn' = IF CanSwitchType THEN orgIn \cup {u} ELSE orgIn
    /\ keep' = IF CanSwitchType THEN keep \cup {u} ELSE keep
    /\ removed' = removed \ {u}
    /\ UNCHANGED <<phase, cap, exists, redeems, refundedR,
                   basket, validated, enrolled, mtype, ctype, live, inactive>>

\* SSO login of an org member: add_user_contracts. No is_full() call. Seeing the
\* org in the token clears keep_until_seen.
OrgLogin(u) ==
    /\ mtype = "managed" /\ phase = "active" /\ u \notin members /\ u \notin inactive
    /\ members' = members \cup {u} /\ orgIn' = orgIn \cup {u}
    /\ removed' = removed \ {u}
    /\ keep' = keep \ {u}
    /\ UNCHANGED <<phase, cap, exists, attachedBy, redeems, refundedR, basket,
                   validated, enrolled, mtype, ctype, live, inactive>>

\* reconcile_user_orgs: SSO no longer lists the org; org membership dropped unless
\* keep_until_seen, and the contract membership with it only for AUTOS contracts
\* (managed) that the date-filtered organization.contracts manager returns.
\* Enrollments untouched.
OrgLeave(u) ==
    /\ u \in members /\ (mtype = "managed" \/ CanSwitchType)
    /\ (CanSwitchType => u \notin keep)
    /\ LET drop == mtype = "managed" /\ (~RemoveSkipsInactive \/ phase = "active")
       IN members' = IF drop THEN members \ {u} ELSE members
    /\ orgIn' = orgIn \ {u}
    /\ removed' = removed \cup {u}
    /\ UNCHANGED <<phase, cap, exists, attachedBy, redeems, refundedR, basket,
                   validated, enrolled, new5>>

\* reconcile_all_user_contracts on a managed contract: add org users missing from
\* the contract (no is_full()), drop contract users missing from the org.
ReconcileAll ==
    /\ CanSwitchType /\ mtype = "managed" /\ phase = "active"
    /\ members' = orgIn
    /\ UNCHANGED <<phase, cap, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled, new5>>

(* ------------------------------ enrollment ----------------------------- *)

Unused(k) == redeems[k] = {} /\ refundedR[k] = {}
Avail(k)  == k \in exists /\ (Unused(k) \/ ctype[k] = "unl")

\* _get_or_create_contract_discount: unused (or unlimited) code, else create one;
\* a created code is ONE_TIME when the contract has a cap, UNLIMITED otherwise.
Pick(u) ==
    /\ phase = "active" /\ u \in members /\ u \notin inactive
    /\ enrolled[u] = "none" /\ basket[u] = "none"
    /\ \E k \in Codes :
         /\ \/ /\ Avail(k)
                /\ exists' = exists /\ ctype' = ctype
            \/ /\ (\A j \in exists : ~Avail(j))
                /\ k \notin exists /\ exists' = exists \cup {k}
                /\ ctype' = [ctype EXCEPT ![k] = IF cap > 0 THEN "one" ELSE "unl"]
         /\ basket' = [basket EXCEPT ![u] = k]
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, attachedBy, redeems,
                   refundedR, validated, enrolled, mtype, live, inactive, keep>>

\* is_valid_for_basket / eligibility_for: code inside its own window, not already
\* redeemed (unless UNLIMITED), user in the contract.
Validate(u) ==
    /\ basket[u] # "none" /\ ~validated[u] /\ u \notin inactive
    /\ (redeems[basket[u]] = {} \/ ctype[basket[u]] = "unl")
    /\ u \in members /\ basket[u] \in live
    /\ validated' = [validated EXCEPT ![u] = TRUE]
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, exists, attachedBy,
                   redeems, refundedR, basket, enrolled, new5>>

\* Order fulfilment: redemption recorded, enrollment created. Fulfilment does not
\* look at dates; a missing membership is re-added (_link_b2b_course_run_contracts)
\* with keep_until_seen. A free order is fulfilled in the same request as validation,
\* so contract and code windows apply; a paid order can be fulfilled later.
Commit(u) ==
    /\ validated[u]
    /\ (Paid \/ (phase = "active" /\ basket[u] \in live))
    /\ (~AtomicCheckout \/ redeems[basket[u]] = {} \/ ctype[basket[u]] = "unl")
    /\ redeems' = [redeems EXCEPT ![basket[u]] = @ \cup {u}]
    /\ enrolled' = [enrolled EXCEPT ![u] = "verified"]
    /\ members' = members \cup {u}
    /\ orgIn' = IF mtype = "managed" \/ CanSwitchType THEN orgIn \cup {u} ELSE orgIn
    /\ keep' = IF CanSwitchType THEN keep \cup {u} ELSE keep
    /\ basket' = [basket EXCEPT ![u] = "none"]
    /\ validated' = [validated EXCEPT ![u] = FALSE]
    /\ UNCHANGED <<phase, cap, removed, exists, attachedBy, refundedR,
                   mtype, ctype, live, inactive>>

\* Refund of the contract order: redemption becomes REFUNDED, learner un-enrolled.
RefundOrder(u, k) ==
    /\ u \in redeems[k]
    /\ redeems' = [redeems EXCEPT ![k] = @ \ {u}]
    /\ refundedR' = [refundedR EXCEPT ![k] = @ \cup {u}]
    /\ enrolled' = [enrolled EXCEPT ![u] = "none"]
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, exists, attachedBy,
                   basket, validated, new5>>

Next ==
    \/ Tick \/ \E p \in {"pre", "active", "expired"} : SetPhase(p)
    \/ \E n \in 0..3 : SetCap(n)
    \/ \E t \in {"managed", "code"} : Switch(t)
    \/ ReconcileAll
    \/ \E k \in Codes : ExpireCode(k)
    \/ \E u \in Users : OrgLogin(u) \/ OrgLeave(u) \/ Pick(u) \/ Validate(u)
                        \/ Commit(u) \/ Deactivate(u)
    \/ \E u \in Users, k \in Codes : Attach(u, k) \/ RefundOrder(u, k)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ phase \in {"pre", "active", "expired"} /\ cap \in 0..3
    /\ members \subseteq Users /\ orgIn \subseteq Users /\ removed \subseteq Users
    /\ exists \subseteq Codes
    /\ attachedBy \in [Codes -> Users \cup {"none"}]
    /\ redeems \in [Codes -> SUBSET Users] /\ refundedR \in [Codes -> SUBSET Users]
    /\ basket \in [Users -> Codes \cup {"none"}]
    /\ validated \in [Users -> BOOLEAN]
    /\ enrolled \in [Users -> {"none", "verified"}]
    /\ mtype \in {"managed", "code"} /\ ctype \in [Codes -> {"one", "unl"}]
    /\ live \subseteq Codes /\ inactive \subseteq Users /\ keep \subseteq Users

\* I1: a contract never holds more members than max_learners (0 = unlimited).
InvWithinCap == cap = 0 \/ Cardinality(members) <= cap

\* I2: a one-time enrollment code is redeemed by at most one order.
InvOneRedemptionPerCode == \A k \in Codes : ctype[k] = "one" => Cardinality(redeems[k]) <= 1

\* I3: the number of enrollment codes does not exceed the seat count (0 = unlimited).
InvCodeCountWithinCap == cap = 0 \/ Cardinality(exists) <= cap

\* I4: a user the org sync removed does not regain membership without logging in again.
InvNoReaddWithoutLogin == members \cap removed = {}

\* I4b: on a managed contract (or one that can switch type) every member is still in
\* the organization. Isolates a membership left behind by org sync from a paid-order
\* re-add, which also restores the org membership.
InvMembersInOrg == (mtype = "managed" \/ CanSwitchType) => members \subseteq orgIn

\* I5: a deactivated user does not keep occupying a seat.
InvNoSeatForInactive == members \cap inactive = {}

\* A1: nobody becomes verified through the contract once its dates have lapsed.
ActNoGrantAfterExpiry ==
    [][\A u \in Users : (enrolled[u] # "verified" /\ enrolled'[u] = "verified")
                          => phase = "active"]_vars

\* A2: nobody becomes verified through a code that has passed its own expiry.
ActNoGrantWithExpiredCode ==
    [][\A u \in Users : (enrolled[u] # "verified" /\ enrolled'[u] = "verified")
                          => basket[u] \in live]_vars

\* A3: a code that is (and stays) ONE_TIME gains no redemption once it has one.
ActOneTimeCodeNotReused ==
    [][\A k \in Codes :
        (ctype[k] = "one" /\ ctype'[k] = "one" /\ redeems[k] # {})
            => redeems'[k] \subseteq redeems[k]]_vars
=============================================================================
