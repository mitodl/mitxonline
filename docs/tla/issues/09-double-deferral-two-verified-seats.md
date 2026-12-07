# 9. Deferring twice from the same original run gives two verified seats for one payment

**Status:** Confirmed (likely a support error)
**Model:** OrderRefundDefer.tla (`order`)
**Properties:** InvVerifiedIsPaid (`SecondOrder`/defer scenarios)
**Code:** `courses/api.py` `defer_enrollment`

## What happens

There is no guard preventing a second deferral from the same source run, and only one payment backs both seats.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar order
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Reject a deferral when the source enrollment is no longer the paid seat.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
course = CourseFactory.create()
a, b, c = (mk_run(course=course) for _ in range(3))
buy_run(u, a)
courses_api.defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
courses_api.defer_enrollment(u, a.courseware_id, c.courseware_id, keep_failed_enrollments=True, force=True)
show(u, a, b, c)
```

**Expected:** only one verified seat for one payment. **Bug:** both `b` and `c` are verified.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** Both deferred-to runs end verified for one payment. The second deferral used `force=True` because the first one leaves the source inactive.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a course with runs A and B; a priced product on A, plus a third run C of the same course.

1. As L1, buy run A.
2. Defer L1 from A to B.
3. Defer L1 from A to C (this needs the force option, `--force`).
4. Check the enrollments for A, B and C.

**Expected:** At most one verified seat for the one payment.
**Actual (issue):** Both B and C are verified. Likely a support-process error.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
