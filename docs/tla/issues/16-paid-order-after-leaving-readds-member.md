# 16. Paid contract order fulfilled after the learner left re-adds them to the org and contract

**Status:** Probably intended
**Model:** B2BSeatsCodes.tla (`seats`)
**Properties:** InvNoReaddWithoutLogin, InvMembersInOrg (`Paid`)
**Code:** `ecommerce` fulfillment for contract orders

## What happens

If the learner leaves between payment and fulfillment, fulfillment adds them back.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar seats
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Confirm intent; a guard is cheap if it is not intended.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

App steps: a learner starts a paid contract checkout, leaves the organization (SCIM removal or admin), then the order is fulfilled (webhook or `fulfill_completed_order`). Check `user.b2b_contracts` and the organization membership afterward.

Shell: build a pending order with `make_purchase(u, run, price, state="pending")`, remove the user's `UserOrganization` and contract link, call `ecommerce.api.fulfill_completed_order(order, ...)`, then inspect `u.b2b_contracts.all()`. Check the exact arguments at `ecommerce/api.py:459`.

The executable version is in `repro_test.py`.

## Test result

**Not tested.** Needs a fulfillment flow with a payment fixture.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Paid contract with a priced product; learner L1 in the organization. Needs a way to delay order fulfillment (ask an engineer).

1. As L1, start a paid checkout for a contract run and stop before fulfillment.
2. Remove L1 from the organization.
3. Let the payment complete and the order fulfill.
4. Check L1's organization and contract membership.

**Expected:** Decide whether L1 should be re-added.
**Actual (issue):** L1 is re-added to the organization and contract. Probably intended.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
