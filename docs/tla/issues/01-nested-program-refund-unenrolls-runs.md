# 1. Program refund downgrades runs still covered by another paid program

**Status:** Confirmed
**Model:** Enrollment.tla (`enrollment`)
**Properties:** ActProgramRefundKeepsOtherEntitlement, InvNoFreeVerifiedRun
**Code:** `courses/api.py` `downgrade_program_enrollment_and_verified_runs`

## What happens

The downgrade matches every run in the refunded program's tree. The nested-program skip is applied to program enrollments but not to runs. Refund nested program Q while parent P is still paid, and runs shared with P are downgraded. If a run has no audit track, the learner is unenrolled from a run they still paid for through P.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar enrollment
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Skip runs covered by any other paid program (`covered_course_ids`). Fixed on the PR #4284 branch; the `RespectOtherProgs` switch is the regression.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
c1, c2 = CourseFactory.create(), CourseFactory.create()
r1 = mk_run(course=c1, audit=False)            # run with no audit track
r2 = mk_run(course=c2)
Q = mk_program(c1)                             # nested program
P = mk_program(c2); P.add_requirement(Q)       # parent contains Q
orderP = buy_program(u, P)                     # P is paid and still in force
orderQ = buy_program(u, Q)
enroll(u, r1, mode="verified")                 # verified by the program purchase
show(u, r1, Q, P)
refund(orderQ)                                 # refund only Q
show(u, r1, Q, P)
```

**Expected:** `r1` stays verified because `P` still covers it.
**Bug:** `r1` is downgraded, or unenrolled because it has no audit track.

Through the app: buy the parent and nested programs as one learner, refund the nested one from Django admin (Ecommerce > Orders > Refund), then open the learner's dashboard.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** `r1` is verified before the refund and `audit` after it, even though `r1` has no audit track. Parent program P is still paid. The test enrolls `r1` as verified without a run order, as a program purchase does.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; parent program P and nested program Q (P requires Q and course B); course A has one run with only the verified mode (no audit track); P and Q have active prices.

1. As L1, buy program P, then buy program Q.
2. Enroll L1 in the verified run of course A (A belongs to Q, and so is covered by P as well).
3. Confirm in the dashboard that A is verified.
4. As a superuser, open Django admin > Ecommerce > Fulfilled orders, open the order for Q, and use Refund with *Perform unenrolls* checked.
5. Wait for the downgrade task, then reload L1's dashboard and the run's enrollment in admin (Courses > Course run enrollments).

**Expected:** Course A stays verified, because P is still paid and covers it.
**Actual (issue):** Course A is downgraded to audit, or L1 is removed from it when it has no audit track.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
