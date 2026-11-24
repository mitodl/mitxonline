# 19. Two members can redeem the same one-time code

**Status:** Unconfirmed (timing)
**Model:** B2BSeatsCodes.tla (`seats`)
**Properties:** InvOneRedemptionPerCode, ActOneTimeCodeNotReused (`AtomicCheckout` off)
**Code:** redemption and checkout

## What happens

If redemption does not re-check validity at fulfillment, two pending checkouts can both succeed. The model assumes the check and use are separate steps.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar seats
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Check for a row lock or unique constraint before treating this as real.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

Needs two overlapping requests, so use the app or two shells:

1. Create a one-time code for a contract (`REDEMPTION_TYPE_ONE_TIME`).
2. As learner A and learner B, add the same code to the basket and start checkout.
3. Fulfill both orders.

**Expected:** the second fulfillment fails. **Unconfirmed:** check for a row lock or unique constraint on redemptions before treating this as real.

The executable version is in `repro_test.py`.

## Test result

**Not tested.** Needs concurrent requests.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** A one-time enrollment code for a contract; learners A and B; two browsers.

1. Both learners add the same code to their baskets.
2. Start both checkouts, then complete the payments close together.
3. Check the code's redemptions in admin.

**Expected:** Only one redemption succeeds.
**Actual (issue):** Two succeed. **Not tested** and timing dependent; a database lock may prevent it.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
