# 32. Any active program enrollment, even audit, suppresses a course purchase's deal

**Status:** Design question
**Model:** HubspotSync.tla (`hubspot`)
**Properties:** InvEveryOrderHasDeal
**Code:** deal sync eligibility

## What happens

A paid course purchase gets no deal if the learner has any active program enrollment.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar hubspot
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Decide whether suppression should require a verified program enrollment.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from unittest import mock
from hubspot_sync.task_helpers import sync_hubspot_deal
u = UserFactory.create()
c = CourseFactory.create(); run = mk_run(course=c); prog = mk_program(c)
courses_api.create_program_enrollments(u, [prog])                       # audit program enrollment
order = buy_run(u, run)
with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as sync:
    sync_hubspot_deal(order)
    print(sync.apply_async.call_count)
```

**Observed:** zero. `_order_is_for_program_enrolled_course` skips the deal for any program enrollment, audit included.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** A control shows a deal is queued with no program enrollment. With an audit program enrollment, none is queued.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 enrolled in a program as audit; a run of a course in that program with a product.

1. Enroll L1 in the program as audit.
2. As L1, buy the run directly.
3. Wait and check HubSpot for a deal for the order.

**Expected:** A deal is created for the purchase.
**Actual (issue):** No deal is created.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
