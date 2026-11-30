# 18. Enrollment-code count can exceed the seat count

**Status:** Confirmed
**Model:** B2BSeatsCodes.tla (`seats`)
**Properties:** InvCodeCountWithinCap
**Code:** `_get_or_create_contract_discount`; `eligibility_for`

## What happens

The discount creation counts refunded redemptions as used, but `eligibility_for` does not, so the two disagree and more codes can exist than seats.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar seats
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Use the same definition of used in both.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from ecommerce.models import Product
from b2b.api import _get_or_create_contract_discount
# contract with max_learners=2, a run in the contract, and that run's product
product = Product.objects.get(...)       # product of a run in the contract
d1 = _get_or_create_contract_discount(product, contract)
# fulfill, then refund, an order that redeemed d1, then call again
d2 = _get_or_create_contract_discount(product, contract)
print(d1.pk, d2.pk, contract.max_learners)
```

**Expected:** a refunded redemption frees its seat. **Bug:** the refunded redemption still counts as used (`REFUNDED` is in the state list), so another code is created while `eligibility_for` treats the first as unused. Compare `Discount.objects.filter(b2b_contract=contract).count()` with `max_learners`.

The executable version is in `repro_test.py`.

## Test result

**Not tested.** Needs a contract with products and redemptions; the refunded-state filter is visible in `b2b/api.py` `_get_or_create_contract_discount`.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** A contract with `max_learners` 2 that uses enrollment codes; two learners; a run in the contract. Engineer help is needed to count codes.

1. Have learner 1 redeem a code and buy the run.
2. Refund that order.
3. Have learner 2 start checkout.
4. In admin > Discounts, filter by the contract and count the codes.

**Expected:** The refunded seat is reused, so the number of codes stays at 2.
**Actual (issue):** A third code is created. **Not tested.**

## Production data

Read-only counts from production on 2026-11-24. 63 capped code contracts could be affected. The comparison of codes against seats was not run, because discount counts are per product and not comparable to the seat cap, so this is not confirmed in production.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
