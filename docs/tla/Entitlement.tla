---------------------------- MODULE Entitlement ----------------------------
(***************************************************************************)
(* Cross-area model: the interactions the separate models cannot see.      *)
(*                                                                         *)
(* One learner, two runs A and B of the same course, at most two orders.   *)
(* An order is priced "full", "flex" (flexible-price discount) or          *)
(* "contract" (a paid B2B contract line). The model shares one state       *)
(* across: orders and PaidCourseRun, enrollment mode and edX, contract     *)
(* membership, certificates, the async refund-downgrade queue, deferral    *)
(* and the HubSpot deal.                                                   *)
(*                                                                         *)
(* Code facts used (ecommerce/api.py, ecommerce/hooks/process_transaction_ *)
(* line.py, courses/api.py, b2b/api.py, hubspot_sync):                     *)
(*  - fulfilment: verified enrollment + PaidCourseRun; a contract line also*)
(*    tags the enrollment with the contract and adds org/contract          *)
(*    membership; sync_hubspot_deal is enqueued unless the purchaser is    *)
(*    B2B.                                                                  *)
(*  - record_order_refund queues perform_downgrade_from_order; the order   *)
(*    goes REFUNDED but PaidCourseRun rows stay. It enqueues no HubSpot    *)
(*    sync and does not touch membership, contract tag or certificates.    *)
(*  - downgrade_learner_from_order downgrades order.purchased_runs (the    *)
(*    fixed order line) to audit if enrolled, with no check for another    *)
(*    fulfilled order, a deferral or a contract.                            *)
(*  - discount eligibility counts FULFILLED redemptions only, so a refund  *)
(*    releases a one-time-per-user (flexible price) discount.              *)
(*  - defer_enrollment moves PaidCourseRun (fulfilled orders only) and     *)
(*    leaves certificates and the HubSpot deal alone.                      *)
(*  - upgrade_user_enrollments_for_contracts (on joining a contract)       *)
(*    upgrades audit enrollments with no change_status.                    *)
(*  - an edX push can fail (keep_failed_enrollments); the retry job        *)
(*    re-pushes local state later.                                          *)
(*                                                                         *)
(* Safety runs use Spec. Liveness runs use FairSpec (weak/strong fairness  *)
(* on the draining, sync and retry actions) so safety stays fast.          *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    CanRepurchase,   \* a second order may be placed (e.g. buy again after a refund)
    HasFlex,         \* a one-time-per-user flexible-price discounted order may be placed
    HasContract,     \* a contract exists: paid contract orders, join and (CanLeave) leave
    CanLeave,        \* contract membership can be removed (org sync, login reconcile)
    HasDefer,        \* support can defer a verified enrollment to the other run
    CanEdxFail,      \* edX can be unavailable, making pushes fail
    HasEdxRetry,     \* the retry job re-pushes local state to edX
    HasResync,       \* a batch job re-syncs the newest order to HubSpot
    SyncOnRefund     \* hypothetical fix: refund and downgrade enqueue a deal sync

Runs   == {"A", "B"}
Orders == {"o1", "o2"}

VARIABLES
    ost,        \* [Orders -> "none"|"pending"|"fulfilled"|"refunded"]
    okind,      \* [Orders -> "full"|"flex"|"contract"]
    orun,       \* [Orders -> Runs]  run on the order line (fixed at checkout)
    pcr,        \* [Orders -> Runs \cup {"none"}]  run its PaidCourseRun points at
    st, md, cs, \* enrollment per run: state, mode, change_status
    btag,       \* [Runs -> BOOLEAN] enrollment carries a b2b_contract
    memberVia,  \* "none" | "purchase" | "join"
    dq,         \* orders whose downgrade task is queued
    edx,        \* [Runs -> "none"|"audit"|"verified"]
    edxUp,      \* edX is reachable
    cert,       \* [Runs -> "none"|"issued"]
    hsSt, hsVer, hsPend  \* HubSpot deal stage, line verified?, queued sync tasks

orderVars == <<ost, okind, orun, pcr>>
enrVars   == <<st, md, cs, btag>>
hubVars   == <<hsSt, hsVer, hsPend>>
vars == <<orderVars, enrVars, memberVia, dq, edx, edxUp, cert, hubVars>>

Init ==
    /\ ost = [o \in Orders |-> "none"] /\ okind = [o \in Orders |-> "full"]
    /\ orun = [o \in Orders |-> "A"]   /\ pcr = [o \in Orders |-> "none"]
    /\ st = [r \in Runs |-> "none"] /\ md = [r \in Runs |-> "audit"]
    /\ cs = [r \in Runs |-> "none"] /\ btag = [r \in Runs |-> FALSE]
    /\ memberVia = "none" /\ dq = {}
    /\ edx = [r \in Runs |-> "none"] /\ edxUp = TRUE
    /\ cert = [r \in Runs |-> "none"]
    /\ hsSt = "none" /\ hsVer = FALSE /\ hsPend = {}

(* ------------------------------ helpers ------------------------------- *)

ActiveV(r) == st[r] = "active" /\ md[r] = "verified"
Member == memberVia # "none"
PaidBy(r) == \E o \in Orders : ost[o] = "fulfilled" /\ pcr[o] = r
Entitled(r) == PaidBy(r) \/ (btag[r] /\ Member)

CurView(r) == IF st[r] = "active" THEN md[r] ELSE "none"
NewView(r) == IF st'[r] = "active" THEN md'[r] ELSE "none"

\* A successful push mirrors the new local state to edX for the runs touched;
\* while edX is down the push fails and edX keeps its old value.
PushTo(S) == edx' = [r \in Runs |-> IF edxUp /\ r \in S THEN NewView(r) ELSE edx[r]]

Settled == {o \in Orders : ost[o] \in {"fulfilled", "refunded"}}
Latest == IF "o2" \in Settled THEN "o2" ELSE IF "o1" \in Settled THEN "o1" ELSE "none"

(* ------------------------------- orders -------------------------------- *)

Checkout(o, r, k) ==
    /\ ost[o] = "none"
    /\ CanRepurchase \/ \A p \in Orders \ {o} : ost[p] = "none"
    \* has_user_purchased_same_courserun: blocked only while a FULFILLED PaidCourseRun
    \* exists, so a REFUNDED order (even one whose downgrade task is still queued) allows it
    /\ ~PaidBy(r)
    /\ \/ k = "full"
       \/ /\ k = "flex" /\ HasFlex
          \* one-time-per-user: only FULFILLED redemptions count (models.py)
          /\ \A p \in Orders : ~(ost[p] = "fulfilled" /\ okind[p] = "flex")
       \* membership is created by the fulfilment hook, so none is needed beforehand
       \/ k = "contract" /\ HasContract
    /\ ost'   = [ost   EXCEPT ![o] = "pending"]
    /\ okind' = [okind EXCEPT ![o] = k]
    /\ orun'  = [orun  EXCEPT ![o] = r]
    /\ UNCHANGED <<pcr, enrVars, memberVia, dq, edx, edxUp, cert, hubVars>>

\* process_transaction_line hooks.
Fulfill(o) ==
    /\ ost[o] = "pending"
    /\ LET r == orun[o] IN
       /\ ost'  = [ost EXCEPT ![o] = "fulfilled"]
       /\ pcr'  = [pcr EXCEPT ![o] = r]
       /\ st'   = [st EXCEPT ![r] = "active"]
       /\ md'   = [md EXCEPT ![r] = "verified"]
       /\ cs'   = [cs EXCEPT ![r] = "none"]
       /\ btag' = [btag EXCEPT ![r] = IF okind[o] = "contract" THEN TRUE ELSE btag[r]]
       /\ memberVia' = IF okind[o] = "contract" /\ memberVia = "none"
                         THEN "purchase" ELSE memberVia
       /\ PushTo({r})
       \* sync_hubspot_deal returns early for B2B purchasers
       /\ hsPend' = IF okind[o] = "contract" \/ Member THEN hsPend ELSE hsPend \cup {o}
    /\ UNCHANGED <<okind, orun, dq, edxUp, cert, hsSt, hsVer>>

\* record_order_refund(unenroll=True): order REFUNDED, task queued, PaidCourseRun kept.
Refund(o) ==
    /\ ost[o] = "fulfilled"
    /\ ost' = [ost EXCEPT ![o] = "refunded"]
    /\ dq'  = dq \cup {o}
    /\ hsPend' = IF SyncOnRefund /\ ~Member THEN hsPend \cup {o} ELSE hsPend
    /\ UNCHANGED <<okind, orun, pcr, enrVars, memberVia, edx, edxUp, cert, hsSt, hsVer>>

\* downgrade_learner_from_order (celery): the order-line run, if enrolled.
Downgrade(o) ==
    /\ UNCHANGED <<orderVars, st, btag, memberVia, edxUp, cert, hsSt, hsVer>>
    /\ o \in dq /\ dq' = dq \ {o}
    /\ LET r == orun[o] IN
       IF st[r] = "active"
         THEN /\ md' = [md EXCEPT ![r] = "audit"]
              /\ cs' = [cs EXCEPT ![r] = "refunded"]
              /\ PushTo({r})
         ELSE /\ UNCHANGED <<md, cs, edx>>
    /\ hsPend' = IF SyncOnRefund /\ ~Member THEN hsPend \cup {o} ELSE hsPend

(* ----------------------------- enrollment ------------------------------ *)

EnrollAudit(r) ==
    /\ st[r] # "active"
    /\ st' = [st EXCEPT ![r] = "active"] /\ md' = [md EXCEPT ![r] = "audit"]
    /\ cs' = [cs EXCEPT ![r] = "none"]
    /\ PushTo({r})
    /\ UNCHANGED <<orderVars, btag, memberVia, dq, edxUp, cert, hubVars>>

\* deactivate_run_enrollment: mode kept, PaidCourseRun rows for the run deleted.
Unenroll(r) ==
    /\ UNCHANGED <<ost, okind, orun, md, btag, memberVia, dq, edxUp, cert, hubVars>>
    /\ st[r] = "active"
    /\ st' = [st EXCEPT ![r] = "inactive"] /\ cs' = [cs EXCEPT ![r] = "unenrolled"]
    /\ pcr' = [o \in Orders |-> IF pcr[o] = r THEN "none" ELSE pcr[o]]
    /\ PushTo({r})

\* defer_enrollment (non-force): verified seat moves, PaidCourseRun follows if FULFILLED.
Defer(f, t) ==
    /\ HasDefer /\ f # t /\ ActiveV(f) /\ cs[f] # "deferred" /\ ~ActiveV(t)
    /\ st' = [st EXCEPT ![t] = "active"]
    /\ md' = [md EXCEPT ![t] = "verified", ![f] = "audit"]
    /\ cs' = [cs EXCEPT ![t] = "none", ![f] = "deferred"]
    /\ pcr' = [o \in Orders |->
                IF pcr[o] = f /\ ost[o] = "fulfilled" THEN t ELSE pcr[o]]
    /\ PushTo({f, t})
    /\ UNCHANGED <<ost, okind, orun, btag, memberVia, dq, edxUp, cert, hubVars>>

(* ------------------------- contract membership ------------------------- *)

Upgradable(r) == st[r] = "active" /\ md[r] = "audit" /\ cs[r] = "none"

\* upgrade_user_enrollments_for_contracts on attach: audit, no change_status.
Join ==
    /\ HasContract /\ memberVia = "none"
    /\ memberVia' = "join"
    /\ md'   = [r \in Runs |-> IF Upgradable(r) THEN "verified" ELSE md[r]]
    /\ btag' = [r \in Runs |-> IF Upgradable(r) THEN TRUE ELSE btag[r]]
    /\ edx'  = [r \in Runs |-> IF Upgradable(r) /\ edxUp THEN "verified" ELSE edx[r]]
    /\ UNCHANGED <<orderVars, st, cs, dq, edxUp, cert, hubVars>>

\* remove_user_contracts / reconcile: rows deleted, enrollments untouched.
Leave ==
    /\ CanLeave /\ Member
    /\ memberVia' = "none"
    /\ UNCHANGED <<orderVars, enrVars, dq, edx, edxUp, cert, hubVars>>

(* ------------------------------ certificates --------------------------- *)

IssueCert(r) ==
    /\ ActiveV(r) /\ cert[r] = "none"
    /\ cert' = [cert EXCEPT ![r] = "issued"]
    /\ UNCHANGED <<orderVars, enrVars, memberVia, dq, edx, edxUp, hubVars>>

(* -------------------------------- edX ---------------------------------- *)

EdxDown ==
    /\ CanEdxFail /\ edxUp /\ edxUp' = FALSE
    /\ UNCHANGED <<orderVars, enrVars, memberVia, dq, edx, cert, hubVars>>

EdxRecover ==
    /\ ~edxUp /\ edxUp' = TRUE
    /\ UNCHANGED <<orderVars, enrVars, memberVia, dq, edx, cert, hubVars>>

\* retry_failed_edx_enrollments
EdxRetry(r) ==
    /\ HasEdxRetry /\ edxUp /\ edx[r] # CurView(r)
    /\ edx' = [edx EXCEPT ![r] = CurView(r)]
    /\ UNCHANGED <<orderVars, enrVars, memberVia, dq, edxUp, cert, hubVars>>

(* -------------------------------- HubSpot ------------------------------ *)

\* The celery task re-checks B2B, then writes whatever the DB holds now.
RunDealSync(o) ==
    /\ o \in hsPend /\ hsPend' = hsPend \ {o}
    /\ IF Member THEN UNCHANGED <<hsSt, hsVer>>
       ELSE /\ hsSt' = ost[o] /\ hsVer' = ActiveV(orun[o])
    /\ UNCHANGED <<orderVars, enrVars, memberVia, dq, edx, edxUp, cert>>

\* sync_db_to_hubspot: orders in id order, so the newest settled order wins.
Resync ==
    /\ HasResync /\ ~Member /\ Latest # "none"
    /\ hsSt' = ost[Latest] /\ hsVer' = ActiveV(orun[Latest])
    /\ UNCHANGED <<orderVars, enrVars, memberVia, dq, edx, edxUp, cert, hsPend>>

Next ==
    \/ \E o \in Orders, r \in Runs, k \in {"full", "flex", "contract"} : Checkout(o, r, k)
    \/ \E o \in Orders : Fulfill(o) \/ Refund(o) \/ Downgrade(o) \/ RunDealSync(o)
    \/ \E r \in Runs : EnrollAudit(r) \/ Unenroll(r) \/ IssueCert(r) \/ EdxRetry(r)
    \/ \E f, t \in Runs : Defer(f, t)
    \/ Join \/ Leave \/ EdxDown \/ EdxRecover \/ Resync

Spec == Init /\ [][Next]_vars

Fair ==
    /\ \A o \in Orders : WF_vars(Downgrade(o)) /\ WF_vars(RunDealSync(o))
    /\ WF_vars(Resync) /\ WF_vars(EdxRecover)
    /\ \A r \in Runs : SF_vars(EdxRetry(r))

FairSpec == Spec /\ Fair

(* ---------------------------- safety properties ------------------------ *)

TypeOK ==
    /\ ost \in [Orders -> {"none", "pending", "fulfilled", "refunded"}]
    /\ okind \in [Orders -> {"full", "flex", "contract"}]
    /\ orun \in [Orders -> Runs] /\ pcr \in [Orders -> Runs \cup {"none"}]
    /\ st \in [Runs -> {"none", "active", "inactive"}] /\ md \in [Runs -> {"audit", "verified"}]
    /\ cs \in [Runs -> {"none", "deferred", "refunded", "unenrolled"}]
    /\ btag \in [Runs -> BOOLEAN]
    /\ memberVia \in {"none", "purchase", "join"} /\ dq \subseteq Orders
    /\ edx \in [Runs -> {"none", "audit", "verified"}] /\ edxUp \in BOOLEAN
    /\ cert \in [Runs -> {"none", "issued"}]
    /\ hsSt \in {"none", "pending", "fulfilled", "refunded"} /\ hsVer \in BOOLEAN
    /\ hsPend \subseteq Orders

\* X1: once refund processing has finished, nobody holds a verified seat that no
\* fulfilled order or contract membership backs (covers refund of a deferred
\* order and of a flexible-price or contract order).
InvNoFreeVerified == dq = {} => \A r \in Runs : ActiveV(r) => Entitled(r)

\* X2 (action property): a step never drops a seat to audit while a fulfilled
\* order still pays for it (a refund's downgrade racing a repurchase).
ActNoLostPaidSeat ==
    [][\A r \in Runs : (ActiveV(r) /\ PaidBy(r)')
        => ~(st'[r] = "active" /\ md'[r] = "audit")]_vars

\* X3: refunding a paid contract order also ends the membership that purchase created.
InvPurchaseMembershipEndsWithRefund ==
    dq = {} => ~(memberVia = "purchase"
                 /\ ~\E o \in Orders : ost[o] = "fulfilled" /\ okind[o] = "contract")

\* X4: a certificate is backed by a payment or contract access (or was earned before a
\* deferral moved the seat). A refund does not revoke it.
InvCertBackedByPayment ==
    \A r \in Runs : cert[r] = "issued" => (Entitled(r) \/ cs[r] = "deferred")

\* X5: certificates never outnumber payments plus contract-tagged enrollments, even
\* after a refund (deferral then a second certificate for one payment).
InvCertsWithinPayments ==
    Cardinality({r \in Runs : cert[r] = "issued"})
        <= Cardinality(Settled) + Cardinality({r \in Runs : btag[r]})

\* X6: once all tasks have run, HubSpot shows the newest order's stage and mode.
HubOK ==
    \/ Member \/ Latest = "none"
    \/ (hsSt = ost[Latest] /\ hsVer = ActiveV(orun[Latest]))

InvHubOKWhenIdle == (dq = {} /\ hsPend = {}) => HubOK

\* X7: when edX is reachable and no task is pending, it agrees with the local mode.
InvEdxAgreesWhenUp == (edxUp /\ dq = {}) => \A r \in Runs : edx[r] = CurView(r)

(* ----------------------------- liveness properties --------------------- *)

\* L1: a refunded order eventually leaves the learner non-verified (or backed again).
LiveRefundDowngrades ==
    \A o \in Orders :
        [](ost[o] = "refunded" => <>(~ActiveV(orun[o]) \/ Entitled(orun[o])))

\* L2: every queued downgrade task is eventually consumed.
LiveQueueDrains == \A o \in Orders : [](o \in dq => <>(o \notin dq))

\* L3: HubSpot eventually matches the database.
LiveHubConverges == [](~HubOK => <>HubOK)

\* L4: a failed edX push is eventually retried successfully.
LiveEdxConverges ==
    \A r \in Runs : [](edx[r] # CurView(r) => <>(edx[r] = CurView(r)))
=============================================================================
