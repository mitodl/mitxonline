# 4. Unenrolling leaves `enrollment_mode` as verified, so reactivation is free

**Status:** Confirmed (local record)
**Model:** Enrollment.tla (`enrollment`)
**Properties:** InvNoFreeVerifiedRun
**Code:** `courses/api.py` `create_local_enrollment`

## What happens

Unenroll marks the record inactive but keeps mode `verified`. A later `create_local_enrollment` reactivates it as verified with no payment.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar enrollment
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Reset the mode on unenroll, or have reactivation re-check entitlement.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
run = mk_run()
order = buy_run(u, run)
e = CourseRunEnrollment.objects.get(user=u, run=run)
courses_api.deactivate_run_enrollment(e, "unenrolled", keep_failed_enrollments=True)
show(u, run)                                   # inactive, mode may still be verified
courses_api.create_local_enrollment(u, run)    # what the edX webhook path calls
show(u, run)
```

**Expected:** a learner with no entitlement is not verified after reactivation.
**Bug:** the row returns active with mode `verified`.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** Strongest form is `test_04b_refund_then_reactivate`: the learner unenrolls, the order is refunded, and `create_local_enrollment` reactivates the row as verified with no payment. The plain unenroll-then-reactivate test also ends verified, but the original order is still fulfilled there, so that form is not free.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with an email address; a run with a priced product; a superuser; and either access to the Open edX instructor dashboard for that run, or an OAuth access token for a staff user (ask an engineer) to call the enrollment webhook directly.

1. As L1, buy the run. In Django admin > Courses > Course run enrollments, confirm L1's enrollment is active with mode `verified`.
2. As L1, unenroll from the run on the dashboard. In admin, confirm the enrollment is now inactive. Note that its mode may still say `verified`.
3. As a superuser, refund the order from Ecommerce > Fulfilled orders > Refund with *Perform unenrolls* checked. Nothing is downgraded, because the enrollment is already inactive.
4. Make Open edX tell MITx Online that L1 is enrolled in the run again. This is the step that triggers the bug. MITx Online mirrors an edX enrollment through its enrollment webhook, `POST /api/openedx_webhook/enrollment/`. Use either way:
   - **From edX:** in the Open edX instructor dashboard for the run, open Membership > Batch Enrollment, enter L1's email and enroll them. The edX plugin then calls the webhook.
   - **Directly:** with a staff user's OAuth bearer token, send a POST to the webhook with a JSON body of `{"email": "<L1's email>", "course_id": "<the run's courseware id>"}`. Leave out `mode`. The webhook then treats the request as an enrollment in the default mode, audit.
5. Wait for the response (201 or 200), then reload L1's enrollment in Django admin and the learner dashboard.

**Expected:** L1 is enrolled as `audit`, because the order was refunded and nothing is paid.
**Actual (issue):** the enrollment is active again with mode `verified` and no valid payment. The webhook reactivates the old row and keeps the stored mode. The mode it received only applies when a new row is created.

**Why step 3 matters:** if you skip the refund, the same steps also end verified, but L1 did pay, so that result is correct. Only the refunded version shows free access.


## Production data

Read-only counts from production on 2026-11-24. 3,585 of 68,460 inactive run enrollments still have mode `verified` (the precondition for a free reactivation). I did not measure how many were later reactivated without payment.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
