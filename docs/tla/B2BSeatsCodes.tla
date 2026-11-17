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
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Managed,        \* TRUE: SSO-managed membership; FALSE: code-attached membership
    Paid,           \* TRUE: enrollment has a price, the order can be fulfilled later
    AtomicCheckout, \* TRUE: validity is re-checked at the moment of redemption
    CanChangeCap,   \* an admin may change max_learners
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
    enrolled    \* [Users -> {"none", "verified"}]

vars == <<phase, cap, members, orgIn, removed, exists, attachedBy, redeems,
          refundedR, basket, validated, enrolled>>

Init ==
    /\ phase = "pre" /\ cap = InitCap
    /\ members = {} /\ orgIn = {} /\ removed = {}
    /\ exists = {k \in Codes : Idx[k] <= InitCap}
    /\ attachedBy = [k \in Codes |-> "none"]
    /\ redeems = [k \in Codes |-> {}] /\ refundedR = [k \in Codes |-> {}]
    /\ basket = [u \in Users |-> "none"] /\ validated = [u \in Users |-> FALSE]
    /\ enrolled = [u \in Users |-> "none"]

Tick ==
    /\ phase # "expired"
    /\ phase' = IF phase = "pre" THEN "active" ELSE "expired"
    /\ UNCHANGED <<cap, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled>>

SetCap(n) ==
    /\ CanChangeCap /\ n \in 1..3 /\ n # cap /\ cap' = n
    /\ UNCHANGED <<phase, members, orgIn, removed, exists, attachedBy, redeems,
                   refundedR, basket, validated, enrolled>>

(* ------------------------------ membership ----------------------------- *)

\* AttachContractApi: single-use code, contract active, seat free; under lock.
Attach(u, k) ==
    /\ ~Managed /\ phase = "active"
    /\ u \notin members /\ k \in exists /\ attachedBy[k] = "none"
    /\ Cardinality(members) < cap
    /\ members' = members \cup {u}
    /\ attachedBy' = [attachedBy EXCEPT ![k] = u]
    /\ UNCHANGED <<phase, cap, orgIn, removed, exists, redeems, refundedR,
                   basket, validated, enrolled>>

\* SSO login of an org member: add_user_contracts. No is_full() call.
OrgLogin(u) ==
    /\ Managed /\ phase = "active" /\ u \notin members
    /\ members' = members \cup {u} /\ orgIn' = orgIn \cup {u}
    /\ removed' = removed \ {u}
    /\ UNCHANGED <<phase, cap, exists, attachedBy, redeems, refundedR, basket,
                   validated, enrolled>>

\* reconcile_user_orgs: SSO no longer lists the org; contract membership dropped,
\* enrollments untouched.
OrgLeave(u) ==
    /\ Managed /\ u \in members
    /\ members' = members \ {u} /\ orgIn' = orgIn \ {u}
    /\ removed' = removed \cup {u}
    /\ UNCHANGED <<phase, cap, exists, attachedBy, redeems, refundedR, basket,
                   validated, enrolled>>

(* ------------------------------ enrollment ----------------------------- *)

Unused(k) == redeems[k] = {} /\ refundedR[k] = {}

\* _get_or_create_contract_discount: unused code, else create one.
Pick(u) ==
    /\ phase = "active" /\ u \in members
    /\ enrolled[u] = "none" /\ basket[u] = "none"
    /\ \E k \in Codes :
         \/ /\ k \in exists /\ Unused(k)
            /\ UNCHANGED exists
         \/ /\ (\A j \in exists : ~Unused(j))
            /\ k \notin exists /\ exists' = exists \cup {k}
         /\ basket' = [basket EXCEPT ![u] = k]
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, attachedBy, redeems,
                   refundedR, validated, enrolled>>

\* is_valid_for_basket / eligibility_for: no FULFILLED redemption, user in contract.
Validate(u) ==
    /\ basket[u] # "none" /\ ~validated[u]
    /\ redeems[basket[u]] = {} /\ u \in members
    /\ validated' = [validated EXCEPT ![u] = TRUE]
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, exists, attachedBy,
                   redeems, refundedR, basket, enrolled>>

\* Order fulfilment: redemption recorded, enrollment created. Fulfilment does not
\* look at dates; a missing membership is re-added (_link_b2b_course_run_contracts).
Commit(u) ==
    /\ validated[u]
    /\ (Paid \/ phase = "active")
    /\ (~AtomicCheckout \/ redeems[basket[u]] = {})
    /\ redeems' = [redeems EXCEPT ![basket[u]] = @ \cup {u}]
    /\ enrolled' = [enrolled EXCEPT ![u] = "verified"]
    /\ members' = members \cup {u}
    /\ orgIn' = IF Managed THEN orgIn \cup {u} ELSE orgIn
    /\ basket' = [basket EXCEPT ![u] = "none"]
    /\ validated' = [validated EXCEPT ![u] = FALSE]
    /\ UNCHANGED <<phase, cap, removed, exists, attachedBy, refundedR>>

\* Refund of the contract order: redemption becomes REFUNDED, learner un-enrolled.
RefundOrder(u, k) ==
    /\ u \in redeems[k]
    /\ redeems' = [redeems EXCEPT ![k] = @ \ {u}]
    /\ refundedR' = [refundedR EXCEPT ![k] = @ \cup {u}]
    /\ enrolled' = [enrolled EXCEPT ![u] = "none"]
    /\ UNCHANGED <<phase, cap, members, orgIn, removed, exists, attachedBy,
                   basket, validated>>

Next ==
    \/ Tick \/ \E n \in 1..3 : SetCap(n)
    \/ \E u \in Users : OrgLogin(u) \/ OrgLeave(u) \/ Pick(u) \/ Validate(u) \/ Commit(u)
    \/ \E u \in Users, k \in Codes : Attach(u, k) \/ RefundOrder(u, k)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ phase \in {"pre", "active", "expired"} /\ cap \in 1..3
    /\ members \subseteq Users /\ orgIn \subseteq Users /\ removed \subseteq Users
    /\ exists \subseteq Codes
    /\ attachedBy \in [Codes -> Users \cup {"none"}]
    /\ redeems \in [Codes -> SUBSET Users] /\ refundedR \in [Codes -> SUBSET Users]
    /\ basket \in [Users -> Codes \cup {"none"}]
    /\ validated \in [Users -> BOOLEAN]
    /\ enrolled \in [Users -> {"none", "verified"}]

\* I1: a contract never holds more members than max_learners.
InvWithinCap == Cardinality(members) <= cap

\* I2: a one-time enrollment code is redeemed by at most one order.
InvOneRedemptionPerCode == \A k \in Codes : Cardinality(redeems[k]) <= 1

\* I3: the number of enrollment codes does not exceed the seat count.
InvCodeCountWithinCap == Cardinality(exists) <= cap

\* I4: a user the org sync removed does not regain membership without logging in again.
InvNoReaddWithoutLogin == members \cap removed = {}

\* A1: nobody becomes verified through the contract once its dates have lapsed.
ActNoGrantAfterExpiry ==
    [][\A u \in Users : (enrolled[u] # "verified" /\ enrolled'[u] = "verified")
                          => phase = "active"]_vars
=============================================================================
