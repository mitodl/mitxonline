# 26. Denying or resetting a request does not remove its external discount

**Status:** Unverified (external service not visible)
**Model:** FlexiblePricing.tla (`fp`)
**Properties:** InvExternalMatchesStatus, ActDenyClearsDiscount
**Code:** `flexiblepricing` deny/reset

## What happens

No code path deletes the external discount when status leaves approved. Whether the external service expires it independently is not visible.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar fp
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Check the external service behavior, then add removal if needed.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
fp = FlexiblePriceFactory.create(status=FlexiblePriceStatus.APPROVED)
fp.status = FlexiblePriceStatus.DENIED; fp.save()                        # or RESET
```

Check whether the discount created on approval is still attached to the learner. **Unverified:** the external service is not visible from the repo.

The executable version is in `repro_test.py`.

## Test result

**Static evidence only.** `flexiblepricing` contains no delete, patch or put call to the external service, so nothing removes a discount on deny or reset. The external service itself was not checked.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** An approved flexible price request with a discount.

1. Change the request to Denied or Reset in admin > Flexible prices.
2. Check the external service for L1's discount.

**Expected:** The discount is removed.
**Actual (issue):** The discount is not removed by anything in this repo. **Unverified** in the external service.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
