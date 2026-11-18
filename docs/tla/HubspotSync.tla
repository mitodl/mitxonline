------------------------------ MODULE HubspotSync ------------------------------
(***************************************************************************)
(* Trigger-driven sync of deals (orders), contacts and certificates to     *)
(* HubSpot.                                                                *)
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
(*  - The task (sync_deal_with_hubspot_targeted) finds an existing deal by *)
(*    dealname (per order) and then by unique_app_id (user + purchased     *)
(*    object), both through HubSpot's SEARCH API; it does not use the      *)
(*    local HubspotObject mapping to find the deal. So every order for the *)
(*    same user/product maps to ONE HubSpot deal, and a deal created just  *)
(*    before a second sync may not be searchable yet.                      *)
(*  - A deal line carries the enrollment's mode and change_status as of    *)
(*    the moment the task ran.                                             *)
(*  - If ensuring the contact fails the task logs, "still returns the deal *)
(*    result" and skips the line items; a line-item error fails the task   *)
(*    after the deal was written. Only 429 / lock errors are retried.      *)
(*  - The contact is found by CURRENT EMAIL in HubSpot; the contact task   *)
(*    (sync_contact_with_hubspot) updates the mapped contact. It is        *)
(*    triggered by user creation, LegalAddress save, profile endpoints and *)
(*    certificate changes, not by a change of User.email, and nothing      *)
(*    removes HubSpot objects when a user is deleted.                      *)
(*  - Certificates sync on every post_save (create AND revoke) through     *)
(*    "crc-<cert id>"; deletion triggers nothing, and the task fails when  *)
(*    the row is gone.                                                     *)
(*  - sync_db_to_hubspot (management command) re-syncs any order at any    *)
(*    time. No periodic deal/certificate reconcile exists in the repo.     *)
(*                                                                         *)
(* Switches (all FALSE reproduces the original model):                     *)
(*  HasBatchResync  an old order can be re-synced later                    *)
(*  CanDropTask     a task may be dropped after its retries run out        *)
(*  DupTasks        a fulfilment (or later change) enqueues the task twice *)
(*  SearchLag       a freshly created deal is not searchable for a while   *)
(*  CanFailLines    a line-item error fails the task after the deal write  *)
(*  CanFailContact  contact creation fails; deal is left unassociated      *)
(*  HasContactSync  model the contact (profile triggers, email lookup)     *)
(*  CanChangeEmail  the user's email changes (no sync trigger)             *)
(*  CanDeleteUser   a user without orders is deleted                       *)
(*  SyncOnChange    FIX VARIANT: refund, downgrade and unenroll enqueue a  *)
(*                  deal sync                                              *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS HasBatchResync, CanDropTask,
          DupTasks, SearchLag, CanFailLines, CanFailContact,
          HasContactSync, CanChangeEmail, CanDeleteUser, SyncOnChange

Orders == {"o1", "o2"}
Ids == {1, 2}
Emails == {"e1", "e2"}

VARIABLES
    ost,        \* [Orders -> "none"|"fulfilled"|"refunded"]   local order state
    em, eact, ecs,   \* enrollment: mode, active, change_status
    dq,         \* order whose downgrade task is queued, or "none"
    pend,       \* [Orders -> 0..2]  deal-sync tasks queued
    inContract, progEnr, everB2B, everProg,
    hsSt, hsMode, hsCs,   \* the HubSpot deal: dealstage, line mode, line change_status
    nDeals, idx,          \* deals existing in HubSpot for this user/product; newest searchable?
    hsDealO, hsLn,        \* order whose data the deal / its line item shows
    hsAssoc,              \* the deal is associated with the purchaser's contact
    lc, lcId, ncert,      \* local certificate: state, row id, how many ever created
    cpend,      \* certificate-sync tasks queued (ids)
    hsC,        \* [Ids -> "absent"|"valid"|"revoked"]  HubSpot certificate objects
    lemail,     \* the user's current email
    hcE,        \* emails currently on HubSpot contacts (one entry per contact)
    mapE,       \* email on the contact the local HubspotObject mapping points at
    ctPend,     \* a contact-sync task is queued
    udel        \* the user has been deleted

ND == <<nDeals, idx, hsDealO, hsLn, hsAssoc>>
CT == <<lemail, hcE, mapE, ctPend, udel>>

vars == <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
          hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, CT>>

Init ==
    /\ ost = [o \in Orders |-> "none"]
    /\ em = "none" /\ eact = FALSE /\ ecs = "none" /\ dq = "none"
    /\ pend = [o \in Orders |-> 0]
    /\ inContract = FALSE /\ progEnr = FALSE /\ everB2B = FALSE /\ everProg = FALSE
    /\ hsSt = "none" /\ hsMode = "none" /\ hsCs = "none"
    /\ nDeals = 0 /\ idx = TRUE /\ hsDealO = "none" /\ hsLn = "none" /\ hsAssoc = FALSE
    /\ lc = "none" /\ lcId = 0 /\ ncert = 0 /\ cpend = {} /\ hsC = [i \in Ids |-> "absent"]
    /\ lemail = "e1" /\ hcE = {} /\ mapE = "none" /\ ctPend = FALSE /\ udel = FALSE

PendEmpty == \A o \in Orders : pend[o] = 0
Idle == PendEmpty /\ dq = "none" /\ cpend = {} /\ ~ctPend

\* Enqueue a deal-sync task. Without DupTasks the queue behaves like a set.
Enq(p, o) == [p EXCEPT ![o] = IF DupTasks THEN IF p[o] < 2 THEN p[o] + 1 ELSE 2 ELSE 1]
EnqTwice(p, o) == Enq(Enq(p, o), o)
Covered == inContract \/ progEnr          \* sync_hubspot_deal returns early

(* -------------------------------- orders ------------------------------- *)

Fulfill(o) ==
    /\ ~udel /\ ost[o] = "none" /\ \A p \in Orders : ost[p] # "fulfilled"
    /\ ost' = [ost EXCEPT ![o] = "fulfilled"]
    /\ em' = "verified" /\ eact' = TRUE /\ ecs' = "none"
    \* fulfil and the payment-resolution path both call sync_hubspot_deal
    /\ pend' = IF Covered THEN pend ELSE EnqTwice(pend, o)
    /\ UNCHANGED <<dq, inContract, progEnr, everB2B, everProg, hsSt, hsMode, hsCs,
                   ND, lc, lcId, ncert, cpend, hsC, CT>>

\* refund_order / record_order_refund / auto-refund / Stripe webhook: no sync
\* (unless the SyncOnChange fix is on).
RefundApi(o) ==
    /\ ost[o] = "fulfilled" /\ dq = "none"
    /\ ost' = [ost EXCEPT ![o] = "refunded"] /\ dq' = o
    /\ pend' = IF SyncOnChange /\ ~Covered THEN Enq(pend, o) ELSE pend
    /\ UNCHANGED <<em, eact, ecs, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, CT>>

\* refund_fulfilled_order management command: unenrolls, then syncs the deal.
RefundCmd(o) ==
    /\ ost[o] = "fulfilled"
    /\ ost' = [ost EXCEPT ![o] = "refunded"]
    /\ eact' = FALSE /\ ecs' = "refunded"
    /\ pend' = IF Covered THEN pend ELSE Enq(pend, o)
    /\ UNCHANGED <<em, dq, inContract, progEnr, everB2B, everProg, hsSt, hsMode, hsCs,
                   ND, lc, lcId, ncert, cpend, hsC, CT>>

\* perform_downgrade_from_order (celery): audit + refunded if still active.
\* No sync, unless the SyncOnChange fix is on.
Downgrade ==
    /\ dq # "none" /\ dq' = "none"
    /\ IF eact THEN /\ em' = "audit" /\ ecs' = "refunded" ELSE UNCHANGED <<em, ecs>>
    /\ pend' = IF SyncOnChange /\ ~Covered THEN Enq(pend, dq) ELSE pend
    /\ UNCHANGED <<ost, eact, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, CT>>

Unenroll ==
    /\ eact /\ eact' = FALSE /\ ecs' = "unenrolled"
    /\ pend' = IF SyncOnChange /\ ~Covered
                 THEN [o \in Orders |-> IF ost[o] # "none" THEN Enq(pend, o)[o] ELSE pend[o]]
                 ELSE pend
    /\ UNCHANGED <<ost, em, dq, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, CT>>

ToggleContract ==
    /\ inContract' = ~inContract /\ everB2B' = (everB2B \/ ~inContract)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, progEnr, everProg, hsSt, hsMode, hsCs,
                   ND, lc, lcId, ncert, cpend, hsC, CT>>

ToggleProgEnr ==
    /\ progEnr' = ~progEnr /\ everProg' = (everProg \/ ~progEnr)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, everB2B, hsSt, hsMode, hsCs,
                   ND, lc, lcId, ncert, cpend, hsC, CT>>

(* ----------------------------- deal syncing ----------------------------- *)

\* _ensure_hubspot_contact_for_user: find by CURRENT email, else create.
EnsureContact ==
    /\ hcE' = hcE \cup {lemail}
    /\ mapE' = lemail

\* Write the deal for order o. failL: a line-item error after the deal write;
\* failC: contact creation fails (deal returned unassociated, lines skipped).
\* viaSearch: the task path, which finds an existing deal only through search.
WriteDeal(o, failL, failC, viaSearch) ==
    /\ hsSt' = ost[o] /\ hsDealO' = o
    /\ IF failL \/ failC THEN UNCHANGED <<hsMode, hsCs, hsLn>>
                         ELSE /\ hsMode' = em /\ hsCs' = ecs /\ hsLn' = o
    /\ hsAssoc' = ~failC
    /\ IF nDeals = 0
         THEN /\ nDeals' = 1 /\ idx' = ~SearchLag
         ELSE IF ~viaSearch \/ idx
                THEN UNCHANGED <<nDeals, idx>>
                ELSE /\ nDeals' = IF nDeals < 2 THEN nDeals + 1 ELSE 2
                     /\ idx' = idx
    /\ IF HasContactSync /\ ~failC THEN EnsureContact ELSE UNCHANGED <<hcE, mapE>>
    /\ UNCHANGED <<lemail, ctPend, udel>>

\* The celery task: re-checks B2B, then writes whatever the DB holds now.
RunDealSync(o, failL, failC) ==
    /\ pend[o] > 0 /\ pend' = [pend EXCEPT ![o] = @ - 1]
    /\ (failL => CanFailLines) /\ (failC => CanFailContact)
    /\ IF inContract THEN UNCHANGED <<hsSt, hsMode, hsCs, ND, CT>>
                     ELSE WriteDeal(o, failL, failC, TRUE)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, inContract, progEnr, everB2B, everProg,
                   lc, lcId, ncert, cpend, hsC>>

\* sync_db_to_hubspot, or any later re-sync of an old order (mapping-based).
BatchResync(o) ==
    /\ HasBatchResync /\ ost[o] # "none" /\ ~inContract
    /\ WriteDeal(o, FALSE, FALSE, FALSE)
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   lc, lcId, ncert, cpend, hsC>>

\* Retries exhausted (429 / lock held): the task is gone and nothing replaces it.
DropDealTask(o) ==
    /\ CanDropTask /\ pend[o] > 0 /\ pend' = [pend EXCEPT ![o] = @ - 1]
    /\ UNCHANGED <<ost, em, eact, ecs, dq, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, CT>>

\* HubSpot's search index catches up with the newest deal.
Index ==
    /\ SearchLag /\ nDeals > 0 /\ ~idx /\ idx' = TRUE
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, nDeals, hsDealO, hsLn, hsAssoc,
                   lc, lcId, ncert, cpend, hsC, CT>>

(* ------------------------------- contacts ------------------------------- *)

\* The user's email changes. Nothing is queued: only post_save with created,
\* LegalAddress saves, profile endpoints and certificate changes trigger.
ChangeEmail ==
    /\ HasContactSync /\ CanChangeEmail /\ ~udel /\ lemail = "e1" /\ lemail' = "e2"
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, hcE, mapE, ctPend, udel>>

\* A profile / legal-address save (or user creation) queues sync_contact_with_hubspot.
ProfileSave ==
    /\ HasContactSync /\ ~udel /\ ~inContract /\ ctPend' = TRUE
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, lemail, hcE, mapE, udel>>

\* sync_contact_with_hubspot: upsert through the local mapping (updates the
\* mapped contact, whatever email it held), skipped for B2B users.
RunContactSync ==
    /\ ctPend /\ ctPend' = FALSE
    /\ IF udel \/ inContract THEN UNCHANGED <<hcE, mapE>>
       ELSE IF mapE = "none"
              THEN /\ hcE' = hcE \cup {lemail} /\ mapE' = lemail
              ELSE /\ hcE' = (hcE \ {mapE}) \cup {lemail} /\ mapE' = lemail
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, lemail, udel>>

\* A user without orders is deleted. No signal removes HubSpot objects.
DeleteUser ==
    /\ CanDeleteUser /\ ~udel /\ \A o \in Orders : ost[o] = "none"
    /\ udel' = TRUE
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, cpend, hsC, lemail, hcE, mapE, ctPend>>

(* ----------------------------- certificates ----------------------------- *)

IssueCert ==
    /\ lc = "none" /\ ncert < 2
    /\ ncert' = ncert + 1 /\ lcId' = ncert + 1 /\ lc' = "issued"
    /\ cpend' = cpend \cup {ncert + 1}                    \* post_save signal
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, hsC, CT>>

RevokeCert ==
    /\ lc = "issued" /\ lc' = "revoked" /\ cpend' = cpend \cup {lcId}
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lcId, ncert, hsC, CT>>

\* process_course_run_grade_certificate with grade 0.0: delete, no sync.
DeleteCert ==
    /\ lc = "issued" /\ lc' = "none"
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lcId, ncert, cpend, hsC, CT>>

SyncCert(i) ==
    /\ i \in cpend /\ cpend' = cpend \ {i}
    /\ IF lc # "none" /\ lcId = i
         THEN hsC' = [hsC EXCEPT ![i] = IF lc = "issued" THEN "valid" ELSE "revoked"]
         ELSE UNCHANGED hsC                               \* DoesNotExist: task fails
    /\ UNCHANGED <<ost, em, eact, ecs, dq, pend, inContract, progEnr, everB2B, everProg,
                   hsSt, hsMode, hsCs, ND, lc, lcId, ncert, CT>>

Next ==
    \/ \E o \in Orders : Fulfill(o) \/ RefundApi(o) \/ RefundCmd(o)
                         \/ (\E fl, fc \in BOOLEAN : RunDealSync(o, fl, fc))
                         \/ BatchResync(o) \/ DropDealTask(o)
    \/ Downgrade \/ Unenroll \/ ToggleContract \/ ToggleProgEnr \/ Index
    \/ ChangeEmail \/ ProfileSave \/ RunContactSync \/ DeleteUser
    \/ IssueCert \/ RevokeCert \/ DeleteCert \/ \E i \in Ids : SyncCert(i)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ ost \in [Orders -> {"none", "fulfilled", "refunded"}]
    /\ em \in {"none", "audit", "verified"} /\ eact \in BOOLEAN
    /\ ecs \in {"none", "refunded", "unenrolled"}
    /\ dq \in Orders \cup {"none"} /\ pend \in [Orders -> 0..2]
    /\ hsSt \in {"none", "fulfilled", "refunded"}
    /\ hsMode \in {"none", "audit", "verified"} /\ hsCs \in {"none", "refunded", "unenrolled"}
    /\ nDeals \in 0..2 /\ idx \in BOOLEAN
    /\ hsDealO \in Orders \cup {"none"} /\ hsLn \in Orders \cup {"none"} /\ hsAssoc \in BOOLEAN
    /\ lc \in {"none", "issued", "revoked"} /\ lcId \in 0..2 /\ ncert \in 0..2
    /\ cpend \subseteq Ids /\ hsC \in [Ids -> {"absent", "valid", "revoked"}]
    /\ lemail \in Emails /\ hcE \subseteq Emails /\ mapE \in Emails \cup {"none"}
    /\ ctPend \in BOOLEAN /\ udel \in BOOLEAN

\* Properties apply once every queued task has run ("idle") and, where marked,
\* for learners the sync is meant to cover (never B2B, never program-enrolled).

\* H1: a refunded order, with nothing else bought, is shown as refunded.
InvRefundReflected ==
    (Idle /\ ~everB2B /\ ~everProg /\ (\E o \in Orders : ost[o] = "refunded")
          /\ (\A o \in Orders : ost[o] # "fulfilled")) => hsSt = "refunded"

\* H1b: as H1, but also for a learner who joined a B2B contract after the deal
\* was synced: the existing deal still ends up refunded.
InvRefundReflectedEvenAfterB2B ==
    (Idle /\ ~everProg /\ hsSt # "none" /\ (\E o \in Orders : ost[o] = "refunded")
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

\* H7: a user/product pair has at most one deal in HubSpot, however many
\* times, and in whatever order, its syncs run.
InvOneHsDeal == nDeals <= 1

\* H8: the deal's line item shows the same order the deal itself shows.
InvDealLineMatchesDeal ==
    (Idle /\ ~everB2B /\ hsDealO # "none") => hsLn = hsDealO

\* H9: every synced deal is associated with the purchaser's contact.
InvDealAssociated ==
    (Idle /\ ~everB2B /\ hsSt # "none") => hsAssoc

\* H10: a user has at most one HubSpot contact.
InvOneContact == Cardinality(hcE) <= 1

\* H11: the HubSpot contact carries the user's current email.
InvContactEmailCurrent ==
    (Idle /\ mapE # "none" /\ ~udel) => mapE = lemail

\* H12: a deleted user leaves no contact behind in HubSpot.
InvDeletedUserErased == udel => hcE = {}
=============================================================================
