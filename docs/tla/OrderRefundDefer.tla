------------------------- MODULE OrderRefundDefer -------------------------
(***************************************************************************)
(* One learner, one course with three runs A, B, C, and one direct order.  *)
(* Models how order fulfilment, PaidCourseRun, deferral, unenrollment and  *)
(* the ASYNC refund downgrade interact:                                    *)
(*   ecommerce.api.record_order_refund -> perform_downgrade_from_order     *)
(*   (celery, queued on commit) -> downgrade_learner_from_order            *)
(*   courses.api.defer_enrollment / CourseRunEnrollment.change_payment_to_run *)
(*                                                                         *)
(* Key facts taken from the code:                                          *)
(*  - The order LINE is fixed at checkout; Order.purchased_runs reads it.  *)
(*  - PaidCourseRun is a separate row that deferral re-points at the new   *)
(*    run (only if its order is FULFILLED) and unenrollment deletes.       *)
(*  - A refund keeps PaidCourseRun rows (order just becomes REFUNDED).     *)
(*  - downgrade_learner_from_order acts only on order.purchased_runs and   *)
(*    only if the enrollment in that run is ACTIVE.                        *)
(*  - defer_enrollment has no check that the source enrollment is verified,*)
(*    and an "already deferred" source skips the downgrade/payment move.   *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    HasReactivate,        \* create_local_enrollment can reactivate an inactive enrollment
    DeferDuringRefundWindow, \* a deferral may run while the downgrade task is still queued
    DeferFromAuditAllowed \* support may defer from an audit enrollment that was never deferred

Runs == {"A", "B", "C"}

VARIABLES
    order,   \* "none" | "pending" | "fulfilled" | "refunded"
    oRun,    \* run on the order line (fixed at checkout)
    pcr,     \* run the PaidCourseRun row points at, or "none"
    st,      \* enrollment state per run: "none" | "active" | "inactive"
    md,      \* "audit" | "verified"
    cs,      \* change_status: "none" | "deferred" | "refunded" | "unenrolled"
    queue    \* a perform_downgrade_from_order task is queued

vars == <<order, oRun, pcr, st, md, cs, queue>>

Init ==
    /\ order = "none" /\ oRun = "A" /\ pcr = "none" /\ queue = FALSE
    /\ st = [r \in Runs |-> "none"]
    /\ md = [r \in Runs |-> "audit"]
    /\ cs = [r \in Runs |-> "none"]

ActiveV(r) == st[r] = "active" /\ md[r] = "verified"

Checkout(r) ==
    /\ order = "none"
    /\ order' = "pending" /\ oRun' = r
    /\ UNCHANGED <<pcr, st, md, cs, queue>>

\* process_transaction_line: verified enrollment + PaidCourseRun for the line's run.
Fulfill ==
    /\ order = "pending"
    /\ order' = "fulfilled"
    /\ st' = [st EXCEPT ![oRun] = "active"]
    /\ md' = [md EXCEPT ![oRun] = "verified"]
    /\ cs' = [cs EXCEPT ![oRun] = "none"]
    /\ pcr' = oRun
    /\ UNCHANGED <<oRun, queue>>

EnrollAudit(r) ==
    /\ st[r] # "active"
    /\ st' = [st EXCEPT ![r] = "active"]
    /\ md' = [md EXCEPT ![r] = "audit"]
    /\ cs' = [cs EXCEPT ![r] = "none"]
    /\ UNCHANGED <<order, oRun, pcr, queue>>

\* deactivate_run_enrollment: mode kept, PaidCourseRun rows for that run deleted.
Unenroll(r) ==
    /\ st[r] = "active"
    /\ st' = [st EXCEPT ![r] = "inactive"]
    /\ cs' = [cs EXCEPT ![r] = "unenrolled"]
    /\ pcr' = IF pcr = r THEN "none" ELSE pcr
    /\ UNCHANGED <<order, oRun, md, queue>>

ReactivateFromEdx(r) ==
    /\ HasReactivate /\ st[r] = "inactive"
    /\ st' = [st EXCEPT ![r] = "active"]
    /\ cs' = [cs EXCEPT ![r] = "none"]
    /\ UNCHANGED <<order, oRun, pcr, md, queue>>

\* courses.api.defer_enrollment(from=f, to=t), non-force, same course.
Defer(f, t) ==
    /\ f # t /\ st[f] = "active"
    /\ (DeferDuringRefundWindow \/ ~queue)
    /\ md[f] = "verified" \/ cs[f] = "deferred" \/ DeferFromAuditAllowed
    /\ LET already == cs[f] = "deferred"
           tAuditActive == st[t] = "active" /\ md[t] = "audit"
           pcr1 == IF tAuditActive /\ pcr = t THEN "none" ELSE pcr
       IN /\ ~(already /\ ActiveV(t))     \* returns early: nothing changes
          /\ st' = [r \in Runs |-> IF r = t THEN "active" ELSE st[r]]
          /\ md' = [r \in Runs |->
                IF r = t THEN "verified"
                ELSE IF r = f /\ ~already THEN "audit" ELSE md[r]]
          /\ cs' = [r \in Runs |->
                IF r = t THEN "none"
                ELSE IF r = f /\ ~already THEN "deferred" ELSE cs[r]]
          /\ pcr' = IF pcr1 = f /\ order = "fulfilled" THEN t ELSE pcr1
    /\ UNCHANGED <<order, oRun, queue>>

\* record_order_refund(unenroll=True): order REFUNDED, downgrade task queued.
Refund ==
    /\ order = "fulfilled"
    /\ order' = "refunded" /\ queue' = TRUE
    /\ UNCHANGED <<oRun, pcr, st, md, cs>>

\* downgrade_learner_from_order: only the run on the order line, only if active.
Downgrade ==
    /\ queue
    /\ queue' = FALSE
    /\ IF st[oRun] = "active"
         THEN /\ md' = [md EXCEPT ![oRun] = "audit"]
              /\ cs' = [cs EXCEPT ![oRun] = "refunded"]
         ELSE UNCHANGED <<md, cs>>
    /\ UNCHANGED <<order, oRun, pcr, st>>

Next ==
    \/ \E r \in Runs : Checkout(r) \/ EnrollAudit(r) \/ Unenroll(r) \/ ReactivateFromEdx(r)
    \/ \E f, t \in Runs : Defer(f, t)
    \/ Fulfill \/ Refund \/ Downgrade

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ order \in {"none", "pending", "fulfilled", "refunded"}
    /\ oRun \in Runs /\ pcr \in Runs \cup {"none"} /\ queue \in BOOLEAN
    /\ st \in [Runs -> {"none", "active", "inactive"}]
    /\ md \in [Runs -> {"audit", "verified"}]
    /\ cs \in [Runs -> {"none", "deferred", "refunded", "unenrolled"}]

\* I1: once a refund has been fully processed, no verified seat remains.
InvRefundLeavesNoVerified ==
    (order = "refunded" /\ ~queue) => \A r \in Runs : ~ActiveV(r)

\* I2: (outside the refund window) one payment backs at most one verified seat,
\* and that seat is the one the PaidCourseRun row points at.
InvVerifiedIsPaid ==
    ~queue => \A r \in Runs : ActiveV(r) => (pcr = r /\ order = "fulfilled")
=============================================================================
