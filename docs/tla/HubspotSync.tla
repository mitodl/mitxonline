------------------------------ MODULE HubspotSync ------------------------------
(***************************************************************************)
(* Trigger-driven sync of deals (orders) and certificates to HubSpot.      *)
(*                                                                         *)
(* Code facts (hubspot_sync/*, ecommerce/api.py, courses/signals.py):      *)
(*  - Every sync task READS THE DATABASE WHEN IT RUNS, so the last task    *)
(*    to run wins and a task needs no payload.                             *)
(*  - sync_hubspot_deal is called from fulfill_completed_order, the        *)
(*    CyberSource response / pending-order resolution paths and the        *)
(*    refund_fulfilled_order management command. record_order_refund, the  *)
(*    Stripe refund webhook, auto-refund and the enrollment downgrade/     *)
(*    unenroll/deferral code never enqueue a deal sync.                    *)
(*  - sync_hubspot_deal returns early if the purchaser is in a B2B contract*)
(*    or already has a (any-mode) active ProgramEnrollment covering one of *)
(*    the order's courses. The task re-checks B2B when it runs.            *)
(*  - The deal's unique_app_id is user + purchased object, not the order,  *)
(*    so every order for the same user/product maps to ONE HubSpot deal.   *)
(*  - A deal line carries the enrollment's mode and change_status as of    *)
(*    the moment the task ran.                                             *)
(*  - Certificates sync on every post_save (create AND revoke) through     *)
(*    "crc-<cert id>"; deletion triggers nothing, and the task fails when  *)
(*    the row is gone.                                                     *)
(*  - sync_db_to_hubspot (management command) re-syncs any order at any    *)
(*    time. No periodic deal/certificate reconcile exists in the repo.     *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS HasBatchResync, CanDropTask

Orders == {"o1", "o2"}
Ids == {1, 2}

VARIABLES
    ost,        \* [Orders -> "none"|"fulfilled"|"refunded"]   local order state
    em, eact, ecs,   \* enrollment: mode, active, change_status
    dq,         \* order whose downgrade task is queued, or "none"
    pend,       \* deal-sync tasks queued
    inContract, progEnr, everB2B, everProg,
    hsSt, hsMode, hsCs,   \* the one HubSpot deal: dealstage, line mode, line change_status
    lc, lcId, ncert,      \* local certificate: state, row id, how many ever created
    cpend,      \* certificate-sync tasks queued (ids)
    hsC         \* [Ids -> "absent"|"valid"|"revoked"]  HubSpot certificate objects

vars == <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
          hsSt, hsMode, hsCs, lc, lcId, ncert, cpend, hsC>>

Init ==
    /\ ost = [o \in Orders |-> "none"]
    /\ em = "none" /\ eact = FALSE /\ ecs = "none" /\ dq = "none" /\ pend = {}
    /\ inContract = FALSE /\ progEnr = FALSE /\ everB2B = FALSE /\ everProg = FALSE
    /\ hsSt = "none" /\ hsMode = "none" /\ hsCs = "none"
    /\ lc = "none" /\ lcId = 0 /\ ncert = 0 /\ cpend = {} /\ hsC = [i \in Ids |-> "absent"]

Idle == pend = {} /\ dq = "none" /\ cpend = {}

(* -------------------------------- orders ------------------------------- *)

Fulfill(o) ==
    /\ ost[o] = "none" /\ \A p \in Orders : ost[p] # "fulfilled"
    /\ ost' = [ost EXCEPT ![o] = "fulfilled"]
    /\ em' = "verified" /\ eact' = TRUE /\ ecs' = "none"
    /\ pend' = IF inContract \/ progEnr THEN pend ELSE pend \cup {o}   \* sync_hubspot_deal
    /\ UNCHANGED <<dq, inContract, progEnr, everB2B, everProg, hsSt, hsMode, hsCs,
                   lc, lcId, ncert, cpend, hsC>>

\* refund_order / record_order_refund / auto-refund / Stripe webhook: no sync.
RefundApi(o) ==
    /\ ost[o] = "fulfilled" /\ dq = "none"
    /\ ost' = [ost EXCEPT ![o] = "refunded"] /\ dq' = o
    /\ UNCHANGED <<em, eact, ecs, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, lc, lcId, ncert, cpend, hsC>>

\* refund_fulfilled_order management command: unenrolls, then syncs the deal.
RefundCmd(o) ==
    /\ ost[o] = "fulfilled"
    /\ ost' = [ost EXCEPT ![o] = "refunded"]
    /\ eact' = FALSE /\ ecs' = "refunded"
    /\ pend' = IF inContract \/ progEnr THEN pend ELSE pend \cup {o}
    /\ UNCHANGED <<em, dq, inContract, progEnr, everB2B, everProg, hsSt, hsMode, hsCs,
                   lc, lcId, ncert, cpend, hsC>>

\* perform_downgrade_from_order (celery): audit + refunded if still active. No sync.
Downgrade ==
    /\ dq # "none" /\ dq' = "none"
    /\ IF eact THEN /\ em' = "audit" /\ ecs' = "refunded" ELSE UNCHANGED <<em, ecs>>
    /\ UNCHANGED <<ost, eact, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, lc, lcId, ncert, cpend, hsC>>

Unenroll ==
    /\ eact /\ eact' = FALSE /\ ecs' = "unenrolled"
    /\ UNCHANGED <<ost, em, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, lc, lcId, ncert, cpend, hsC>>

ToggleContract ==
    /\ inContract' = ~inContract /\ everB2B' = (everB2B \/ ~inContract)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, progEnr, everProg, hsSt, hsMode, hsCs,
                   lc, lcId, ncert, cpend, hsC>>

ToggleProgEnr ==
    /\ progEnr' = ~progEnr /\ everProg' = (everProg \/ ~progEnr)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, everB2B, hsSt, hsMode, hsCs,
                   lc, lcId, ncert, cpend, hsC>>

(* ----------------------------- deal syncing ----------------------------- *)

WriteDeal(o) ==
    /\ hsSt' = ost[o] /\ hsMode' = em /\ hsCs' = ecs

\* The celery task: re-checks B2B, then writes whatever the DB holds now.
RunDealSync(o) ==
    /\ o \in pend /\ pend' = pend \ {o}
    /\ IF inContract THEN UNCHANGED <<hsSt, hsMode, hsCs>> ELSE WriteDeal(o)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, inContract, progEnr, everB2B, everProg,
                   lc, lcId, ncert, cpend, hsC>>

\* sync_db_to_hubspot, or any later re-sync of an old order.
BatchResync(o) ==
    /\ HasBatchResync /\ ost[o] # "none" /\ ~inContract
    /\ WriteDeal(o)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   lc, lcId, ncert, cpend, hsC>>

\* Retries exhausted (429 / lock held): the task is gone and nothing replaces it.
DropDealTask(o) ==
    /\ CanDropTask /\ o \in pend /\ pend' = pend \ {o}
    /\ UNCHANGED <<ost, em, eact, ecs, dq, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, lc, lcId, ncert, cpend, hsC>>

(* ----------------------------- certificates ----------------------------- *)

IssueCert ==
    /\ lc = "none" /\ ncert < 2
    /\ ncert' = ncert + 1 /\ lcId' = ncert + 1 /\ lc' = "issued"
    /\ cpend' = cpend \cup {ncert + 1}                    \* post_save signal
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, hsC>>

RevokeCert ==
    /\ lc = "issued" /\ lc' = "revoked" /\ cpend' = cpend \cup {lcId}
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, lcId, ncert, hsC>>

\* process_course_run_grade_certificate with grade 0.0: delete, no sync.
DeleteCert ==
    /\ lc = "issued" /\ lc' = "none"
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, lcId, ncert, cpend, hsC>>

SyncCert(i) ==
    /\ i \in cpend /\ cpend' = cpend \ {i}
    /\ IF lc # "none" /\ lcId = i
         THEN hsC' = [hsC EXCEPT ![i] = IF lc = "issued" THEN "valid" ELSE "revoked"]
         ELSE UNCHANGED hsC                               \* DoesNotExist: task fails
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, lc, lcId, ncert>>

Next ==
    \/ \E o \in Orders : Fulfill(o) \/ RefundApi(o) \/ RefundCmd(o) \/ RunDealSync(o)
                         \/ BatchResync(o) \/ DropDealTask(o)
    \/ Downgrade \/ Unenroll \/ ToggleContract \/ ToggleProgEnr
    \/ IssueCert \/ RevokeCert \/ DeleteCert \/ \E i \in Ids : SyncCert(i)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ ost \in [Orders -> {"none", "fulfilled", "refunded"}]
    /\ em \in {"none", "audit", "verified"} /\ eact \in BOOLEAN
    /\ ecs \in {"none", "refunded", "unenrolled"}
    /\ dq \in Orders \cup {"none"} /\ pend \subseteq Orders
    /\ hsSt \in {"none", "fulfilled", "refunded"}
    /\ hsMode \in {"none", "audit", "verified"} /\ hsCs \in {"none", "refunded", "unenrolled"}
    /\ lc \in {"none", "issued", "revoked"} /\ lcId \in 0..2 /\ ncert \in 0..2
    /\ cpend \subseteq Ids /\ hsC \in [Ids -> {"absent", "valid", "revoked"}]

\* Properties apply once every queued task has run ("idle") and, where marked,
\* for learners the sync is meant to cover (never B2B, never program-enrolled).

\* H1: a refunded order, with nothing else bought, is shown as refunded.
InvRefundReflected ==
    (Idle /\ ~everB2B /\ ~everProg /\ (\E o \in Orders : ost[o] = "refunded")
          /\ (\A o \in Orders : ost[o] # "fulfilled")) => hsSt = "refunded"

\* H2: every order for a non-B2B learner has a deal in HubSpot.
InvEveryOrderHasDeal ==
    (Idle /\ ~everB2B /\ (\E o \in Orders : ost[o] # "none")) => hsSt # "none"

\* H3: the deal line shows the learner's current enrollment mode and status.
InvDealMatchesEnrollment ==
    (Idle /\ ~everB2B /\ ~everProg /\ hsSt # "none") => (hsMode = em /\ hsCs = ecs)

\* H4: a fulfilled order is never shown as refunded because an older order for
\* the same product was re-synced later.
InvDealReflectsFulfilled ==
    (Idle /\ ~everB2B /\ ~everProg /\ (\E o \in Orders : ost[o] = "fulfilled")) => hsSt = "fulfilled"

\* H5: no certificate that no longer exists locally is still valid in HubSpot.
InvNoStaleHsCert ==
    Idle => \A i \in Ids : hsC[i] = "valid" => (lc = "issued" /\ lcId = i)

\* H6: one learner/run has at most one certificate object in HubSpot.
InvOneHsCert ==
    Idle => Cardinality({i \in Ids : hsC[i] # "absent"}) <= 1
=============================================================================
