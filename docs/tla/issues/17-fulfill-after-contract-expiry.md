# 17. Fulfilling a paid contract order after the contract expires still grants verified

**Status:** Probably intended
**Model:** B2BSeatsCodes.tla (`seats`)
**Properties:** ActNoGrantAfterExpiry (`DatesChange`)
**Code:** `ecommerce` fulfillment

## What happens

The learner paid before expiry, so access is granted, but the contract's end date is not checked at fulfillment.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar seats
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Confirm intent.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

App steps: set a contract's end date in the past in the CMS after a learner has started checkout, then fulfill the order. Shell: same as issue 16, but edit the contract's end date instead of removing the user. Check `show(u, run)` for a verified enrollment.

The executable version is in `repro_test.py`.

## Test result

**Not tested.** Needs a fulfillment flow with a payment fixture.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Paid contract run; learner L1; the contract's end date is editable in the CMS.

1. As L1, start a paid checkout and stop before fulfillment.
2. Set the contract's end date to the past in the CMS.
3. Complete the payment.
4. Check L1's enrollment.

**Expected:** Decide whether payment made before expiry is honored.
**Actual (issue):** L1 is verified. Probably intended.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
