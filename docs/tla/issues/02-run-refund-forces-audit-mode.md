# 2. Refunding a directly bought run forces audit mode, even when the run has no audit track

**Status:** Confirmed
**Model:** Enrollment.tla (`enrollment`)
**Properties:** InvModeExists
**Code:** `ecommerce/api.py` `downgrade_learner_from_order`

## What happens

The downgrade sets the enrollment mode to audit without checking that the run offers an audit track. On a verified-only run the learner ends in a mode that does not exist for that run.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar enrollment
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Check for an audit track first; unenroll or leave as-is when none exists, matching the program path.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
run = mk_run(audit=False)
order = buy_run(u, run)
print(run.has_free_audit)                      # False
refund(order)
show(u, run)
```

**Expected:** the learner is not placed in a mode the run does not offer.
**Bug:** the enrollment is set to `audit` anyway.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** After the refund the enrollment mode is `audit` on a run with no audit mode.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a run with only the verified mode (no audit track) and a priced product.

1. As L1, buy the run and confirm it shows as verified.
2. As a superuser, refund the order from Fulfilled orders with *Perform unenrolls* checked.
3. Check the enrollment in admin (Courses > Course run enrollments) and in the dashboard.

**Expected:** L1 is unenrolled or left in a mode the run offers.
**Actual (issue):** The enrollment mode is `audit`, which the run does not offer.

## Production data

Read-only counts from production on 2026-11-24. 62 of 5,710 course runs have no audit mode (55 live), and 33 offer only the verified mode (28 live). Nearly every enrollment in the 28 live verified-only runs is active and verified (for example 157 of 166 in one run), so a refund that sets the mode to audit would leave learners in a mode their run does not offer. I did not count refunds that have already done this.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
