# 10. `defer_enrollment` does not check the source mode, so deferring an audit learner grants a free verified seat

**Status:** Design question (support action)
**Model:** OrderRefundDefer.tla (`order`)
**Properties:** InvVerifiedIsPaid (`DeferFromAuditAllowed`)
**Code:** `courses/api.py` `defer_enrollment`

## What happens

A support-initiated deferral from an audit enrollment produces a verified enrollment with no payment.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar order
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Decide whether this is intended. If not, require a verified source.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
course = CourseFactory.create()
a, b = mk_run(course=course), mk_run(course=course)
enroll(u, a, mode="audit")                                # never paid
courses_api.defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
show(u, a, b)
```

**Bug:** `b` is verified with no order.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** Deferring an audit learner produces a verified enrollment with no order.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with no purchase; runs A and B in the same course.

1. Enroll L1 in A as audit.
2. Defer L1 from A to B.
3. Check the enrollment in B.

**Expected:** B is audit, or the deferral is refused.
**Actual (issue):** B is verified with no order. Decide whether support deferrals from audit are allowed.

## Production data

Read-only counts from production on 2026-11-24. 275,503 active, untagged, verified run enrollments have no fulfilled `PaidCourseRun`. Of those, 273,463 are in runs with no products (free or legacy), 274,090 were created in 2026, 68,180 belong to a user with a verified program enrollment, and 189 are in contract runs. About 2,000 are in runs that have a product and no paid order. Only 2 are `deferred` and have no paid program. The headline figure is mostly benign, and the 2,000 are the ones worth a closer look.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
