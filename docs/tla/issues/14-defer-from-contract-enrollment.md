# 14. Deferring from a contract-upgraded enrollment gives a free verified seat on a public run

**Status:** Design question
**Model:** B2BContract.tla (`b2b`)
**Properties:** InvNoFreeVerified (`HasDefer`)
**Code:** `courses/api.py` `defer_enrollment`

## What happens

The new enrollment on a public run is verified with no payment, and the contract tag stays on the old enrollment.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar b2b
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Decide whether contract seats can be deferred into public runs.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from b2b.factories import ContractPageFactory
u = UserFactory.create()
contract = ContractPageFactory.create(membership_type="managed")
course = CourseFactory.create()
a, pub = mk_run(course=course), mk_run(course=course)     # pub is not in the contract
a.b2b_contracts.add(contract); u.b2b_contracts.add(contract)
enroll(u, a, mode="verified")
CourseRunEnrollment.objects.filter(user=u, run=a).update(b2b_contract=contract)
courses_api.defer_enrollment(u, a.courseware_id, pub.courseware_id, keep_failed_enrollments=True)
show(u, a, pub)
```

**Observed:** `pub` is verified with no order and the contract tag remains on `a`.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** The deferred-to public run is verified with no PaidCourseRun.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 in a managed contract; a contract run A and a public run P of the same course.

1. Enroll L1 in A as verified through the contract.
2. Defer L1 from A to P (`defer_enrollment`).
3. Check the enrollment in P and the tag on A.

**Expected:** Contract seats cannot be deferred into a public run, or a payment is required.
**Actual (issue):** P is verified with no order, and the tag stays on A.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
