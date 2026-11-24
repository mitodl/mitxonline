# 33. Dropped tasks are never replaced

**Status:** Possibly handled outside the repo
**Model:** HubspotSync.tla (`hubspot`), Entitlement.tla (`entitlement`)
**Properties:** LiveHubConverges (needs `FairSpec`), `HasBatchResync`
**Code:** no periodic deal or certificate reconcile in the repo

## What happens

A dropped task leaves HubSpot out of date permanently. The model only converges when a batch resync exists.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar hubspot
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Check for an external reconcile job. If none, add one.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

Needs a HubSpot sandbox or mocks. Drop a queued sync (for example, stop the worker while an order is fulfilled, then purge the queue), then check whether any scheduled job in `main/celery.py` or `hubspot_sync` re-sends the deal. The management command `sync_db_to_hubspot` can repair it, but only when someone runs it. **Check:** whether an external scheduler runs it.

The executable version is in `repro_test.py`.

## Test result

**Static evidence only.** `CELERY_BEAT_SCHEDULE` contains no HubSpot task, so nothing in the repo replaces a dropped sync. An external scheduler could still run `sync_db_to_hubspot`.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** An environment where you can stop the HubSpot sync queue.

1. Stop the HubSpot worker.
2. Complete a purchase as L1, then purge the queue and restart the worker.
3. Wait a day and check whether the deal appears.

**Expected:** The deal appears from a periodic reconcile.
**Actual (issue):** It never appears unless someone runs `sync_db_to_hubspot`.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
