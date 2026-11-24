# 29. Enrollment changes after a deal sync are not pushed

**Status:** Confirmed
**Model:** HubspotSync.tla (`hubspot`)
**Properties:** InvDealMatchesEnrollment, InvDealLineMatchesDeal
**Code:** downgrade, unenroll, deferral paths

## What happens

Deal lines show the old mode and `change_status` after a downgrade, unenroll or deferral.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar hubspot
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Trigger a sync after each enrollment mode change.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from unittest import mock
u = UserFactory.create()
course = CourseFactory.create(); a, b = mk_run(course=course), mk_run(course=course)
order = buy_run(u, a)
with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as sync:
    courses_api.defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
    print("deal syncs queued:", sync.apply_async.call_count)
```

**Bug:** zero, so deal lines keep the old mode and `change_status`. Repeat with `deactivate_run_enrollment` and a refund downgrade.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** A control shows the helper queues one sync. A deferral queues none.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with a paid order and a synced HubSpot deal.

1. Defer L1 to another run (`defer_enrollment`), or downgrade or unenroll L1.
2. Open the deal line in HubSpot.

**Expected:** Deal lines show the new mode and `change_status`.
**Actual (issue):** They keep the old values.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
