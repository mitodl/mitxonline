# Issues found with the TLA+ models

Each file describes one issue the models flagged. The first line of each gives its status. A status other than Confirmed means the trace needs a check against production or a decision from the team.

The properties and scenario switches named in each file are the closest matches in `run_tlc.sh` and the `.tla` files. To reproduce, run the model named in the file:

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar <model>
```

Run `bash run_tlc.sh` with no model to see the model names. TLC prints the counterexample trace for any violated property.

| # | Issue | Status |
|---|---|---|
| 1 | [Program refund downgrades runs still covered by another paid program](01-nested-program-refund-unenrolls-runs.md) | Confirmed |
| 2 | [Refunding a directly bought run forces audit mode, even when the run has no audit track](02-run-refund-forces-audit-mode.md) | Confirmed |
| 3 | [Run refund ignores entitlement from a paid program](03-run-refund-ignores-program-entitlement.md) | Confirmed |
| 4 | [Unenrolling leaves `enrollment_mode` as verified, so reactivation is free](04-unenroll-leaves-verified-mode.md) | Confirmed (local record) |
| 5 | [Free verified program enrollment enables $0 orders for more runs](05-free-program-verified-opens-zero-orders.md) | Depends on program requirement configuration |
| 6 | [Inactive program enrollment can become verified](06-upgrade-program-enrollment-without-active-check.md) | Confirmed |
| 8 | [Deferral between refund and the async downgrade has the same effect](08-deferral-between-refund-and-downgrade.md) | Confirmed |
| 9 | [Deferring twice from the same original run gives two verified seats for one payment](09-double-deferral-two-verified-seats.md) | Confirmed (likely a support error) |
| 10 | [`defer_enrollment` does not check the source mode, so deferring an audit learner grants a free verified seat](10-defer-from-audit-grants-verified.md) | Design question (support action) |
| 11 | [Program refund downgrades a contract member's top-level program enrollment](11-program-refund-downgrades-contract-member.md) | Confirmed |
| 12 | [Joining a contract does not tag already-verified enrollments](12-join-contract-does-not-tag-verified-enrollments.md) | Design question |
| 13 | [Contract access outlives membership](13-contract-access-outlives-membership.md) | Design question |
| 14 | [Deferring from a contract-upgraded enrollment gives a free verified seat on a public run](14-defer-from-contract-enrollment.md) | Design question |
| 15 | [Managed (SSO) contracts ignore `max_learners`](15-managed-contract-ignores-max-learners.md) | Confirmed gap |
| 16 | [Paid contract order fulfilled after the learner left re-adds them to the org and contract](16-paid-order-after-leaving-readds-member.md) | Probably intended |
| 17 | [Fulfilling a paid contract order after the contract expires still grants verified](17-fulfill-after-contract-expiry.md) | Probably intended |
| 18 | [Enrollment-code count can exceed the seat count](18-code-count-exceeds-seat-count.md) | Confirmed |
| 19 | [Two members can redeem the same one-time code](19-one-time-code-redeemed-twice.md) | Unconfirmed (timing) |
| 20 | [Refund never revokes the course certificate, and the refund window ignores certificates](20-refund-does-not-revoke-certificate.md) | Confirmed |
| 21 | [Program refund leaves the program certificate in force](21-program-refund-keeps-program-certificate.md) | Confirmed |
| 23 | [Certificate stays in force without a passing grade](23-certificate-without-passing-grade.md) | Confirmed |
| 24 | [Program certificates are never re-validated after issue](24-program-certificate-never-revalidated.md) | Possibly intended |
| 25 | [Each approved save creates another external discount](25-duplicate-external-discounts.md) | Valid in code; not occurring in production (the discount task cannot run) |
| 26 | [Denying or resetting a request does not remove its external discount](26-deny-keeps-external-discount.md) | Unverified (external service not visible) |
| 27 | [Retiring a tier, or its discount window ending, silently removes an approved learner's discount](27-retired-tier-drops-approved-discount.md) | Confirmed in code |
| 28 | [API refunds, auto-refunds and the Stripe webhook never enqueue a deal sync](28-refund-never-syncs-hubspot-deal.md) | Confirmed |
| 29 | [Enrollment changes after a deal sync are not pushed](29-enrollment-changes-not-pushed-to-hubspot.md) | Confirmed |
| 30 | [Certificate deletion leaves a valid certificate in HubSpot, and reissue creates a second object](30-certificate-delete-leaves-hubspot-cert.md) | Confirmed |
| 31 | [A shared deal key lets an older queued sync overwrite a newer fulfilled order](31-shared-deal-key-stale-overwrite.md) | Assumes upserts are keyed on `unique_app_id` |
| 32 | [Any active program enrollment, even audit, suppresses a course purchase's deal](32-audit-program-enrollment-suppresses-deal.md) | Design question |
| 33 | [Dropped tasks are never replaced](33-dropped-hubspot-tasks-never-replaced.md) | Possibly handled outside the repo |

## Production data

On 2026-11-24 read-only counts were taken from production (counts only, no learner data) for the issues below. Each issue file has a "Production data" section with the figures. These show whether the end state exists, not that the described code path caused it.

| Reading | Issues |
|---|---|
| Occurring in the data | 13, 21 (consistent), 23 (consistent, upper bound) |
| Exposure exists, no case found | 2, 3, 4, 6, 7, 10, 20 |
| Not occurring | 11, 12, 15, 25 (discount task cannot run), 27 |
| Not testable from the database | 5, 8, 9, 14, 16, 17, 18, 19, 24, 26, 28-33 |

All 100 contracts are free (no price or zero), so contract seats are never paid. A payment for a contract run is a public purchase.

## Fixed

These issues were fixed on `main` and their files were removed. The models were updated to match.

- Refunding a deferred order downgraded the original run, not the deferred-to run (was 7). `Order.enrolled_paid_runs` (#4371) now includes the run the `PaidCourseRun` points at. Issue 8 is the part this does not cover.
- Revoking a course certificate left an issued program certificate (was 22). `revoke_program_certificates_if_requirements_unmet` (#4368) now re-checks the affected program certificates, and any program that requires them.

## Retracted

Two early results were model errors and are not issues:

- A grade of 0.0 deleting revoked certificates. The code deletes through `.objects`, which hides them.
- External discounts created for a zero-discount tier. The code skips zero amounts.

## For QA

Each issue file has a "Steps for QA" section. Start with [QA_GUIDE.md](QA_GUIDE.md).

## Shell setup

Each issue file has a "Reproduce in the app or Django shell" section. The shell steps use `repro_helpers.py` in this folder. Start a shell against a local database, never production:

```bash
docker compose exec web python manage.py shell_plus
```

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

`mock_edx()` patches out the Open edX calls. If the file is not visible inside the container, paste its contents into the shell instead. The helpers are `mk_run`, `mk_program`, `enroll`, `buy_run`, `buy_program`, `refund` and `show`. `refund` records the refund and then runs the body of the Celery downgrade task inline.


## Test results

`repro_test.py` runs the repros as pytest tests against `main` (last run 2026-11-24 on `2a8fbe02`, when every test but the since-fixed ones reproduced). Each test asserts the correct behavior, so a failing test means the issue reproduces. Run it with:

```bash
docker compose build web    # the image must match uv.lock
docker compose run --rm web pytest docs/tla/issues/repro_test.py -n0 --no-cov \
  -W ignore::pytest.PytestUnraisableExceptionWarning
```

Results by issue:

| Result | Issues |
|---|---|
| Reproduced | 2, 3, 4, 6, 8, 9, 10, 14, 15, 20, 21, 23, 25, 27, 28, 29, 32 |
| Behavior reproduced, bug unclear | 11, 12 |
| Observed, policy question | 13 |
| Supported by other tests | 24 |
| Static evidence only | 26, 30, 33 |
| Not tested | 5, 16, 17, 18, 19, 31 |

Issues 28, 29, 32 and 27 have a control step proving the test can see the behavior it says is missing. The external HubSpot and discount services were mocked or not reached.
