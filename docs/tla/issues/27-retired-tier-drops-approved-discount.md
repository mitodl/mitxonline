# 27. Retiring a tier, or its discount window ending, silently removes an approved learner's discount

**Status:** Confirmed in code
**Model:** FlexiblePricing.tla (`fp`)
**Properties:** InvApprovedGetsDiscount (`CanRetireTier`)
**Code:** tier lookup at pricing time

## What happens

Approved learners are priced from the tier live, so a retired or expired tier drops their discount without notice.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar fp
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Snapshot the tier on approval, or block retirement while approvals reference it.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
fp = FlexiblePriceFactory.create(status=FlexiblePriceStatus.APPROVED)
tier = fp.tier
tier.current = False; tier.save()                                        # retire the tier
```

Then price the course for that learner (`flexiblepricing.api.determine_courseware_flexible_price_discount`) or open the checkout basket. **Bug:** the learner's discount is gone with no notice.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** A control shows the discount resolves while the tier is current. After the tier is retired, `determine_courseware_flexible_price_discount` returns `None`.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with an approved flexible price request; a current tier.

1. Open the checkout for the course as L1 and note the discounted price.
2. In admin > Flexible price tiers, clear *Current* on L1's tier.
3. Reload the checkout.

**Expected:** The approved discount is kept, or a clear notice is shown.
**Actual (issue):** The discount disappears with no notice.

## Production data

Read-only counts from production on 2026-11-24. 0 of 13,969 approved or auto-approved flexible price rows have a non-current tier or no tier. Not occurring in current data.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
