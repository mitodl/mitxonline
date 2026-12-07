# 8. Deferral between refund and the async downgrade has the same effect

**Status:** Confirmed
**Model:** OrderRefundDefer.tla (`order`)
**Properties:** InvRefundLeavesNoVerified (`DeferDuringRefundWindow`)
**Code:** `ecommerce/tasks.py` `perform_downgrade_from_order`; `courses/api.py` `defer_enrollment`

## What happens

The order-line half of this was fixed in #4371: the downgrade now also covers the run the `PaidCourseRun` points at. It does not help here, because deferral only moves a `PaidCourseRun` whose order is fulfilled. After the refund the row stays on the original run.

Refund commits, then a deferral runs before the Celery downgrade task. The task downgrades the original run, so the deferred-to run stays verified.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar order
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Block deferral for refunded orders, and make `change_payment_to_run` (or the downgrade task) follow the learner to the deferred-to run for a refunded order.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
course = CourseFactory.create()
a, b = mk_run(course=course), mk_run(course=course)
order = buy_run(u, a)
refund(order, run_tasks=False)                            # refund recorded, downgrade task not yet run
courses_api.defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
ecommerce_api.downgrade_enrollments_from_order(order.pk)  # the queued task now runs
show(u, a, b)
```

**Expected:** no verified seat remains. **Bug:** `b` is verified.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** Refund recorded, deferral, then the downgrade task: `b` is verified.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a course with runs A and B; a priced product on A. Needs control over timing, so ask an engineer to pause the Celery worker.

1. Pause the Celery worker.
2. Refund the order for A (admin refund with *Perform unenrolls*).
3. Defer L1 from A to B.
4. Resume the worker and let the downgrade task finish.
5. Check the enrollments for A and B.

**Expected:** No verified seat remains.
**Actual (issue):** B is verified.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
