# 31. A shared deal key lets an older queued sync overwrite a newer fulfilled order

**Status:** Assumes upserts are keyed on `unique_app_id`
**Model:** HubspotSync.tla (`hubspot`)
**Properties:** InvDealReflectsFulfilled, InvOneHsDeal
**Code:** deal sync tasks

## What happens

Two orders map to one deal. A queued sync for the older order can run last and overwrite the newer one.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar hubspot
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Verify the key, then make the sync read current order state at run time.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create(); run = mk_run()
o1 = buy_run(u, run)                                                   # older order
o2 = buy_run(u, run)                                                   # newer order, same product
from hubspot_sync.tasks import sync_deal_with_hubspot
# with a sandbox token configured:
sync_deal_with_hubspot(o2.pk)                                          # newer order first
sync_deal_with_hubspot(o1.pk)                                          # older order last
```

**Assumes** upserts are keyed on `unique_app_id` and both orders resolve to one key. Read `hubspot_sync/api.py` to confirm the key before testing.

The executable version is in `repro_test.py`.

## Test result

**Not tested.** Needs a HubSpot sandbox and the upsert key.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Two orders for the same learner and product, synced to HubSpot.

1. Create order 1, then order 2 for the same product.
2. Make the sync for order 2 run first, then order 1 (ask an engineer to control the queue).
3. Open the deal in HubSpot.

**Expected:** The deal reflects the newer order.
**Actual (issue):** It reflects the older order. **Not tested.**

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
