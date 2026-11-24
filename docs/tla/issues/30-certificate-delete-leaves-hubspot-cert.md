# 30. Certificate deletion leaves a valid certificate in HubSpot, and reissue creates a second object

**Status:** Confirmed
**Model:** HubspotSync.tla (`hubspot`)
**Properties:** InvNoStaleHsCert, InvOneHsCert
**Code:** certificate delete and sync

## What happens

Deleting a certificate is not propagated, and a reissue is not matched to the old HubSpot object.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar hubspot
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Propagate deletes and key certificate objects on a stable id.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create(); run = mk_run()
cert = CourseRunCertificateFactory.create(user=u, course_run=run)
cert.delete()                                                           # or set the grade to 0.0 and reprocess
```

In HubSpot (or a mocked `hubspot_sync.api`), check that the certificate object still exists, then reissue and check for a second object. Needs a HubSpot sandbox or mocks.

The executable version is in `repro_test.py`.

## Test result

**Static evidence only.** `hubspot_sync` has no `post_delete` or `pre_delete` handler, so a certificate delete is not sent. Not run against HubSpot.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with a certificate synced to HubSpot.

1. Delete or revoke the certificate in admin.
2. Check HubSpot for the certificate object.
3. Reissue the certificate and check again.

**Expected:** The old object is removed or updated, with one object after reissue.
**Actual (issue):** The old object remains, and reissue adds a second. **Needs a HubSpot sandbox.**

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
