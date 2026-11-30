# 20. Refund never revokes the course certificate, and the refund window ignores certificates

**Status:** Confirmed
**Model:** Certificates.tla (`cert`)
**Properties:** InvCertImpliesVerified
**Code:** `ecommerce/api.py` refund; certificate handling

## What happens

A learner can earn a certificate, refund the order, and keep the certificate.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar cert
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Revoke or block refund once a certificate is issued; decide which.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from courses.models import CourseRunCertificate
u = UserFactory.create()
run = mk_run()
order = buy_run(u, run)
CourseRunCertificateFactory.create(user=u, course_run=run)
refund(order)
print(CourseRunCertificate.objects.filter(user=u, course_run=run).exists())
```

**Expected:** the certificate is revoked or the refund is blocked. **Bug:** it remains. Through the app: complete a course, refund from Django admin, then open the learner's certificates.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** The course certificate still exists after the refund.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 who bought a run, passed it and holds a course certificate.

1. As L1, buy the run and complete it so a certificate is issued (or issue one in admin > Course run certificates).
2. Refund the order with *Perform unenrolls* checked.
3. Open admin > Course run certificates and the learner's certificate page.

**Expected:** The certificate is revoked or the refund is blocked.
**Actual (issue):** The certificate is still valid.

## Production data

Read-only counts from production on 2026-11-24. 14,751 of 401,348 unrevoked course certificates belong to an enrollment in audit mode, and 11 have no enrollment row. None has `change_status=refunded`. Certificates on audit enrollments may be legitimate, so this is weak evidence.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
