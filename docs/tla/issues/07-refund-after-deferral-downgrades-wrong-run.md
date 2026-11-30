# 7. Refunding a deferred order downgrades the original run, not the deferred-to run

**Status:** Confirmed
**Model:** OrderRefundDefer.tla (`order`)
**Properties:** InvRefundLeavesNoVerified, ActPaidSeatNotDowngraded
**Code:** `ecommerce/api.py` refund and `PaidCourseRun` handling

## What happens

The order line is fixed at checkout to the original run, but `PaidCourseRun` moves on deferral. Refund downgrades the original run, so the learner keeps a verified seat in the deferred-to run after refund.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar order
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Resolve the run to downgrade through `PaidCourseRun`, not the order line. Highest-impact finding in this area.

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
courses_api.defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
show(u, a, b)                                             # b verified, a audit
refund(order)
show(u, a, b)
```

**Expected:** `b` is no longer verified after the refund.
**Bug:** `b` stays verified because the downgrade targets run `a`, the run on the order line.

Through the app: staff defer the learner in the Django admin or the deferral sheet, then refund the order.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** After deferring from `a` to `b` and refunding the order, `a` is audit and `b` is still verified.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a course with runs A and B; a priced product on A.

1. As L1, buy run A.
2. Defer L1 from A to B (support: `defer_enrollment --user L1 --from-run A --to-run B`, or the deferral sheet).
3. Confirm L1 is verified in B and audit in A.
4. As a superuser, refund the order for A with *Perform unenrolls* checked.
5. Check the enrollments for A and B.

**Expected:** L1 has no verified seat after the refund.
**Actual (issue):** B stays verified. Only A is downgraded.

## Production data

Read-only counts from production on 2026-11-24. 875 `PaidCourseRun` rows point at a different run than their fulfilled order's line, which is what a deferral of a paid learner leaves behind. 1,113 enrollments have `change_status=deferred`. All 875 orders are fulfilled and none is refunded, so no learner has been hit yet. The exposure is real, but the count is approximate: the query compared each paid run against any line on its order and did not dedupe by order.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
