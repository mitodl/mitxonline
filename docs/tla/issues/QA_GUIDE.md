# QA guide for the TLA+ findings

Each issue file has a "Steps for QA" section. This page covers what they share.

## Accounts and data

- **Superuser:** Django admin and the internal refund view (`/int_admin/refund`, reached from Ecommerce > Fulfilled orders > Refund). Only superusers can refund.
- **Learners:** at least two, L1 and L2, with complete profiles so checkout is not blocked.
- **Courses:** a course with two runs (A and B) that are open for enrollment, each with a priced verified product and an audit mode. Make a second run-only course whose run has only the verified mode (no audit track).
- **Programs:** a program with a few courses, plus a second program nested inside a parent.
- **Contracts:** a managed contract and a code contract in the CMS (Wagtail), with runs attached.
- **Payments:** the QA environment's test payment gateway and test card.

## Common actions

| Action | How |
|---|---|
| Buy a run or program | Learner dashboard or course page > Enroll > checkout with the test card |
| Refund | Django admin > Ecommerce > Fulfilled orders > open the order > Refund. Check **Perform unenrolls** or no downgrade runs. |
| Refund without the gateway | `python manage.py refund_fulfilled_order <reference number>`. This also syncs HubSpot, so do not use it for issue 28. |
| Defer | `python manage.py defer_enrollment --user <email> --from-run <id> --to-run <id> -k` (add `--force` where the steps say so) |
| Unenroll | Learner dashboard, or `unenroll_learners` |
| Check an enrollment | Django admin > Courses > Course run enrollments or Program enrollments (mode, active, contract) |
| Check a certificate | Django admin > Course run certificates or Program certificates |
| Override a grade | Django admin > Course run grades |

## Notes

- Refund downgrades run in a background task, so wait for it before checking.
- Steps marked **Not tested** or **Unverified** were not confirmed by the automated tests. Check the "Test result" section in the same issue file first.
- Issues 11, 12 and 13 may be intended behavior. Raise them with the team before filing bugs.
- These steps come from reading the code and the automated tests in `repro_test.py`. The admin menu names have not been clicked through, so adjust them to the QA environment.
