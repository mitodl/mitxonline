------------------------- MODULE OrderRefundDefer -------------------------
(***************************************************************************)
(* One learner, one course with three runs A, B, C, and up to two direct   *)
(* orders. Models how order fulfilment, PaidCourseRun, deferral,           *)
(* unenrollment and the ASYNC refund downgrade interact:                   *)
(*   ecommerce.api.record_order_refund -> perform_downgrade_from_order     *)
(*   (celery, queued on commit) -> downgrade_learner_from_order            *)
(*   courses.api.defer_enrollment / CourseRunEnrollment.change_payment_to_run *)
(*                                                                         *)
(* Key facts taken from the code:                                          *)
(*  - The order LINE is fixed at checkout; Order.purchased_runs reads it.  *)
(*  - PaidCourseRun is a separate row that deferral re-points at the new   *)
(*    run (only if its order is FULFILLED) and unenrollment deletes.       *)
(*  - A refund keeps PaidCourseRun rows (order just becomes REFUNDED).     *)
(*  - downgrade_learner_from_order acts on order.enrolled_paid_runs (the  *)
(*    order lines plus the runs its PaidCourseRun rows point at, minus     *)
(*    runs another fulfilled order also pays for) and only if the          *)
(*    enrollment in that run is ACTIVE. A deferral moves PaidCourseRun     *)
(*    only for a FULFILLED order, so a refunded order's row stays put.     *)
(*  - defer_enrollment has no check that the source enrollment is verified,*)
(*    and an "already deferred" source skips the downgrade/payment move.   *)
(*                                                                         *)
(* Extension switches (all FALSE = the original single-order model):       *)
(*  NoDefer          disable deferral (control for the other switches)     *)
(*  SecondOrder      a second order o2 (re-purchase after refund, or a     *)
(*                   purchase made while the first refund task is queued)  *)
(*  MultiItem        orders may carry two lines (ENABLE_MULTIPLE_CART_ITEMS) *)
(*  NonAtomicFulfill fulfilment writes enrollment then PaidCourseRun per   *)
(*                   line, and may raise between any two writes. The order *)
(*                   falls back to PENDING (viewflow restores the source   *)
(*                   state) but the writes are NOT rolled back, as in      *)
(*                   check_and_process_pending_orders_for_resolution, which *)
(*                   fulfils with no transaction.atomic.                   *)
(*  RedeliverTask    perform_downgrade_from_order (acks_late) is delivered *)
(*                   again after it already ran                            *)
(*  LateCancel       Order.cancel (source=ANY, no state guard in           *)
(*                   process_stripe_checkout_expired) hits a PENDING or    *)
(*                   FULFILLED order                                       *)
(*                                                                         *)
(* Already guarded in the code, so not modeled as events: a second refund  *)
(* (refund() has source=FULFILLED; process_stripe_refund_updated skips     *)
(* REFUNDED orders) and a second fulfilment (fulfill() has source=PENDING; *)
(* the checkout callbacks only process PENDING orders).                    *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    HasReactivate,        \* create_local_enrollment can reactivate an inactive enrollment
    DeferDuringRefundWindow, \* a deferral may run while the downgrade task is still queued
    DeferFromAuditAllowed, \* support may defer from an audit enrollment that was never deferred
    NoDefer,
    SecondOrder,
    MultiItem,
    NonAtomicFulfill,
    RedeliverTask,
    LateCancel

Runs   == {"A", "B", "C"}
Orders == {"o1", "o2"}
Usable == IF SecondOrder THEN Orders ELSE {"o1"}
LineSets == IF MultiItem THEN {s \in SUBSET Runs : Cardinality(s) \in {1, 2}}
                         ELSE {s \in SUBSET Runs : Cardinality(s) = 1}
Rank == [r \in Runs |-> IF r = "A" THEN 1 ELSE IF r = "B" THEN 2 ELSE 3]

VARIABLES
    order,   \* per order: "none" | "pending" | "fulfilled" | "refunded" | "canceled"
    lines,   \* per order: runs on its lines (fixed at checkout)
    pcr,     \* per order: runs its PaidCourseRun rows point at
    fp,      \* per order: runs enrolled by an in-flight fulfilment, row not yet written
    crashed, \* per order: "no" | "clean" (nothing to trip on) | "stuck" (rows exist, retry hits IntegrityError)
    st,      \* enrollment state per run: "none" | "active" | "inactive"
    md,      \* "audit" | "verified"
    cs,      \* change_status: "none" | "deferred" | "refunded" | "unenrolled"
    queue,   \* per order: a perform_downgrade_from_order task is queued
    done     \* per order: its downgrade task has run at least once

vars == <<order, lines, pcr, fp, crashed, st, md, cs, queue, done>>

Init ==
    /\ order   = [o \in Orders |-> "none"]
    /\ lines   = [o \in Orders |-> {}]
    /\ pcr     = [o \in Orders |-> {}]
    /\ fp      = [o \in Orders |-> {}]
    /\ crashed = [o \in Orders |-> "no"]
    /\ queue   = [o \in Orders |-> FALSE]
    /\ done    = [o \in Orders |-> FALSE]
    /\ st = [r \in Runs |-> "none"]
    /\ md = [r \in Runs |-> "audit"]
    /\ cs = [r \in Runs |-> "none"]

ActiveV(r) == st[r] = "active" /\ md[r] = "verified"

\* A fulfilled order still backs a PaidCourseRun row on r.
PaidFulfilled(r) == \E o \in Orders : order[o] = "fulfilled" /\ r \in pcr[o]

Checkout(o, L) ==
    /\ o \in Usable /\ order[o] = "none" /\ (o = "o1" \/ order["o1"] # "none")
    /\ L \in LineSets
    /\ order' = [order EXCEPT ![o] = "pending"]
    /\ lines' = [lines EXCEPT ![o] = L]
    /\ UNCHANGED <<pcr, fp, crashed, st, md, cs, queue, done>>

\* process_transaction_line: verified enrollment + PaidCourseRun for each line.
Fulfill(o) ==
    /\ ~NonAtomicFulfill /\ order[o] = "pending"
    /\ order' = [order EXCEPT ![o] = "fulfilled"]
    /\ st' = [r \in Runs |-> IF r \in lines[o] THEN "active" ELSE st[r]]
    /\ md' = [r \in Runs |-> IF r \in lines[o] THEN "verified" ELSE md[r]]
    /\ cs' = [r \in Runs |-> IF r \in lines[o] THEN "none" ELSE cs[r]]
    /\ pcr' = [pcr EXCEPT ![o] = lines[o]]
    /\ UNCHANGED <<lines, fp, crashed, queue, done>>

\* Non-atomic fulfilment: lines are processed in order; per line the verified
\* enrollment is written, then PaidCourseRun.objects.create.
LowerDone(o, r) == \A s \in lines[o] : Rank[s] < Rank[r] => s \in pcr[o]

FulfillEnroll(o, r) ==
    /\ NonAtomicFulfill /\ order[o] = "pending" /\ crashed[o] # "stuck"
    /\ r \in lines[o] /\ r \notin pcr[o] /\ r \notin fp[o] /\ LowerDone(o, r)
    /\ st' = [st EXCEPT ![r] = "active"]
    /\ md' = [md EXCEPT ![r] = "verified"]
    /\ cs' = [cs EXCEPT ![r] = "none"]
    /\ fp' = [fp EXCEPT ![o] = fp[o] \cup {r}]
    /\ UNCHANGED <<order, lines, pcr, crashed, queue, done>>

FulfillRow(o, r) ==
    /\ NonAtomicFulfill /\ order[o] = "pending" /\ crashed[o] # "stuck"
    /\ r \in fp[o]
    /\ pcr' = [pcr EXCEPT ![o] = pcr[o] \cup {r}]
    /\ fp'  = [fp  EXCEPT ![o] = fp[o] \ {r}]
    /\ UNCHANGED <<order, lines, crashed, st, md, cs, queue, done>>

FulfillFinish(o) ==
    /\ NonAtomicFulfill /\ order[o] = "pending" /\ crashed[o] # "stuck"
    /\ lines[o] # {} /\ lines[o] \subseteq pcr[o] /\ fp[o] = {}
    /\ order' = [order EXCEPT ![o] = "fulfilled"]
    /\ UNCHANGED <<lines, pcr, fp, crashed, st, md, cs, queue, done>>

\* An exception between two writes. The order is back to PENDING with whatever
\* was written left in place. A retry re-creates line 1's PaidCourseRun, which
\* violates unique_together(user, course_run, order) if the row is already there.
CrashFulfill(o) ==
    /\ NonAtomicFulfill /\ order[o] = "pending" /\ crashed[o] = "no"
    /\ (fp[o] # {} \/ pcr[o] # {})
    /\ crashed' = [crashed EXCEPT ![o] = IF pcr[o] = {} THEN "clean" ELSE "stuck"]
    /\ fp' = [fp EXCEPT ![o] = {}]
    /\ UNCHANGED <<order, lines, pcr, st, md, cs, queue, done>>

EnrollAudit(r) ==
    /\ st[r] # "active"
    /\ st' = [st EXCEPT ![r] = "active"]
    /\ md' = [md EXCEPT ![r] = "audit"]
    /\ cs' = [cs EXCEPT ![r] = "none"]
    /\ UNCHANGED <<order, lines, pcr, fp, crashed, queue, done>>

\* deactivate_run_enrollment: mode kept, PaidCourseRun rows for that run deleted.
Unenroll(r) ==
    /\ st[r] = "active"
    /\ st' = [st EXCEPT ![r] = "inactive"]
    /\ cs' = [cs EXCEPT ![r] = "unenrolled"]
    /\ pcr' = [o \in Orders |-> pcr[o] \ {r}]
    /\ UNCHANGED <<order, lines, fp, crashed, md, queue, done>>

ReactivateFromEdx(r) ==
    /\ HasReactivate /\ st[r] = "inactive"
    /\ st' = [st EXCEPT ![r] = "active"]
    /\ cs' = [cs EXCEPT ![r] = "none"]
    /\ UNCHANGED <<order, lines, pcr, fp, crashed, md, queue, done>>

\* courses.api.defer_enrollment(from=f, to=t), non-force, same course.
Defer(f, t) ==
    /\ ~NoDefer
    /\ f # t /\ st[f] = "active"
    /\ (DeferDuringRefundWindow \/ \A o \in Orders : ~queue[o])
    /\ md[f] = "verified" \/ cs[f] = "deferred" \/ DeferFromAuditAllowed
    /\ LET already == cs[f] = "deferred"
           tAuditActive == st[t] = "active" /\ md[t] = "audit"
           pcr1 == [o \in Orders |-> IF tAuditActive THEN pcr[o] \ {t} ELSE pcr[o]]
           mv == {o \in Orders : order[o] = "fulfilled" /\ f \in pcr1[o]}
           first == IF "o1" \in mv THEN "o1" ELSE "o2"
       IN /\ ~(already /\ ActiveV(t))     \* returns early: nothing changes
          /\ st' = [r \in Runs |-> IF r = t THEN "active" ELSE st[r]]
          /\ md' = [r \in Runs |->
                IF r = t THEN "verified"
                ELSE IF r = f /\ ~already THEN "audit" ELSE md[r]]
          /\ cs' = [r \in Runs |->
                IF r = t THEN "none"
                ELSE IF r = f /\ ~already THEN "deferred" ELSE cs[r]]
          \* change_payment_to_run moves the first fulfilled order's row
          /\ pcr' = [o \in Orders |->
                IF mv # {} /\ o = first THEN (pcr1[o] \ {f}) \cup {t} ELSE pcr1[o]]
    /\ UNCHANGED <<order, lines, fp, crashed, queue, done>>

\* record_order_refund(unenroll=True): order REFUNDED, downgrade task queued.
Refund(o) ==
    /\ order[o] = "fulfilled"
    /\ order' = [order EXCEPT ![o] = "refunded"]
    /\ queue' = [queue EXCEPT ![o] = TRUE]
    /\ UNCHANGED <<lines, pcr, fp, crashed, st, md, cs, done>>

\* Order.enrolled_paid_runs: the order's lines and its PaidCourseRun runs, less
\* runs a different fulfilled order also pays for.
PaidElsewhere(o, r) == \E p \in Orders : p # o /\ order[p] = "fulfilled" /\ r \in pcr[p]
Covered(o) == {r \in lines[o] \cup pcr[o] : ~PaidElsewhere(o, r)}

\* downgrade_learner_from_order: only the runs the order covers, only if active.
DowngradeEffect(o) ==
    /\ md' = [r \in Runs |-> IF r \in Covered(o) /\ st[r] = "active" THEN "audit" ELSE md[r]]
    /\ cs' = [r \in Runs |-> IF r \in Covered(o) /\ st[r] = "active" THEN "refunded" ELSE cs[r]]

Downgrade(o) ==
    /\ queue[o]
    /\ queue' = [queue EXCEPT ![o] = FALSE]
    /\ done'  = [done  EXCEPT ![o] = TRUE]
    /\ DowngradeEffect(o)
    /\ UNCHANGED <<order, lines, pcr, fp, crashed, st>>

\* acks_late redelivery: the same task body runs again against the same order id,
\* with no check that the order is still the only thing backing the seat.
Redeliver(o) ==
    /\ RedeliverTask /\ order[o] = "refunded" /\ done[o] /\ ~queue[o]
    /\ DowngradeEffect(o)
    /\ UNCHANGED <<order, lines, pcr, fp, crashed, st, queue, done>>

\* Order.cancel has source=ANY; process_stripe_checkout_expired calls it with no
\* state check, and check_and_process_pending_orders_for_resolution cancels PENDING.
Cancel(o) ==
    /\ LateCancel /\ order[o] \in {"pending", "fulfilled"}
    /\ order' = [order EXCEPT ![o] = "canceled"]
    /\ UNCHANGED <<lines, pcr, fp, crashed, st, md, cs, queue, done>>

Next ==
    \/ \E o \in Orders, L \in LineSets : Checkout(o, L)
    \/ \E o \in Orders : Fulfill(o) \/ FulfillFinish(o) \/ CrashFulfill(o)
                         \/ Refund(o) \/ Downgrade(o) \/ Redeliver(o) \/ Cancel(o)
    \/ \E o \in Orders, r \in Runs : FulfillEnroll(o, r) \/ FulfillRow(o, r)
    \/ \E r \in Runs : EnrollAudit(r) \/ Unenroll(r) \/ ReactivateFromEdx(r)
    \/ \E f, t \in Runs : Defer(f, t)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ order   \in [Orders -> {"none", "pending", "fulfilled", "refunded", "canceled"}]
    /\ lines   \in [Orders -> SUBSET Runs]
    /\ pcr     \in [Orders -> SUBSET Runs]
    /\ fp      \in [Orders -> SUBSET Runs]
    /\ crashed \in [Orders -> {"no", "clean", "stuck"}]
    /\ queue   \in [Orders -> BOOLEAN]
    /\ done    \in [Orders -> BOOLEAN]
    /\ st \in [Runs -> {"none", "active", "inactive"}]
    /\ md \in [Runs -> {"audit", "verified"}]
    /\ cs \in [Runs -> {"none", "deferred", "refunded", "unenrolled"}]

\* I1: once a refund has been fully processed, no verified seat remains that a
\* fulfilled order does not back.
InvRefundLeavesNoVerified ==
    ((\E o \in Orders : order[o] = "refunded") /\ \A o \in Orders : ~queue[o]) =>
        \A r \in Runs : ActiveV(r) => PaidFulfilled(r)

\* I2: (outside the refund window) every verified seat is backed by the
\* PaidCourseRun row of a fulfilled order.
\* While a non-atomic fulfilment is in flight (order PENDING) a verified seat
\* without its row is expected, so those states are exempt.
InvVerifiedIsPaid ==
    ((\A o \in Orders : ~queue[o])
        /\ (NonAtomicFulfill => \A o \in Orders : order[o] # "pending")) =>
        \A r \in Runs : ActiveV(r) => PaidFulfilled(r)

\* A4 (action property): no step takes a seat that a fulfilled order backs from
\* verified to audit. Fires when a refund task of an OLD order (queued, or
\* redelivered) runs after the learner re-purchased the same run.
ActPaidSeatNotDowngraded ==
    [][\A r \in Runs :
        (ActiveV(r) /\ PaidFulfilled(r)) => ~(st'[r] = "active" /\ md'[r] = "audit")]_vars

\* A4b (action property): the same, restricted to a redelivered task, i.e. a
\* step that neither consumes a queued task nor records a first run. Scenarios
\* that use it disable deferral, which also takes a paid seat to audit.
ActRedeliveryKeepsPaidSeat ==
    [][(queue' = queue /\ done' = done) => \A r \in Runs :
        (ActiveV(r) /\ PaidFulfilled(r)) => ~(st'[r] = "active" /\ md'[r] = "audit")]_vars

\* I5: an order whose fulfilment failed is never left PENDING with PaidCourseRun
\* rows that make every retry fail.
InvNoStrandedPendingOrder ==
    \A o \in Orders : ~(crashed[o] = "stuck" /\ order[o] = "pending")

\* I6: a canceled order does not leave a verified seat backed by its own rows.
InvCanceledOrderBacksNoSeat ==
    \A o \in Orders : order[o] = "canceled" => \A r \in pcr[o] : ~ActiveV(r)
=============================================================================
