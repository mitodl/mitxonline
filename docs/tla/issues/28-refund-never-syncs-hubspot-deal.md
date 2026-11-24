# 28. API refunds, auto-refunds and the Stripe webhook never enqueue a deal sync

**Status:** Confirmed
**Model:** HubspotSync.tla (`hubspot`)
**Properties:** InvRefundReflected
**Code:** `record_order_refund` and callers

## What happens

Deals stay Closed Won in HubSpot after the refund.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar hubspot
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Enqueue a deal sync from `record_order_refund` and after the downgrade task. Cheapest fix.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from unittest import mock
u = UserFactory.create(); run = mk_run()
order = buy_run(u, run)
with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as sync:
    refund(order)
    print("deal syncs queued:", sync.apply_async.call_count)
```

**Expected:** at least one. **Bug:** zero. The management command `refund_fulfilled_order` does call `sync_hubspot_deal`, but `refund_order`, `auto_refund_request` and the Stripe refund webhook only call `record_order_refund`.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** A control shows `sync_hubspot_deal` queues one sync. `refund` (record refund plus downgrade) queues none.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with a paid order; access to HubSpot (or its logs); the admin refund view (not the management command, which does sync).

1. As L1, buy a run and wait for the deal in HubSpot.
2. Refund the order through Fulfilled orders > Refund.
3. Wait a few minutes and open the deal in HubSpot.

**Expected:** The deal shows the refund.
**Actual (issue):** The deal still shows Closed Won.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
