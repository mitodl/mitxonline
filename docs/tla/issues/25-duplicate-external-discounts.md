# 25. Each approved save creates another external discount

**Status:** Confirmed
**Model:** FlexiblePricing.tla (`fp`)
**Properties:** InvOneExternalDiscount
**Code:** `flexiblepricing` approval save

## What happens

Admin edits and the auto-approved to approved change each create another external discount, so a learner can hold several.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar fp
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Create the discount only on the transition into approved, or make creation idempotent.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from flexiblepricing.factories import FlexiblePriceFactory
from flexiblepricing.constants import FlexiblePriceStatus
fp = FlexiblePriceFactory.create(status=FlexiblePriceStatus.APPROVED)   # post_save signal queues the task
fp.justification = "edited by admin"; fp.save()                          # queues it again
```

Run with Celery eager (the dev default) and count the discounts or external discounts created for the learner. **Bug:** one per save. Through the app: edit an approved request in Django admin twice.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** The external discount call ran twice for one approved request after an admin edit (the external call was mocked).

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with a flexible price request; the external discount service in the QA environment (or an engineer reading its logs).

1. Submit L1's flexible pricing request and approve it in admin > Flexible prices.
2. Edit the approved request (for example, change the justification) and save again.
3. Count discounts created for L1, in the external service or its logs.

**Expected:** One discount.
**Actual (issue):** One per save, so two or more.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
