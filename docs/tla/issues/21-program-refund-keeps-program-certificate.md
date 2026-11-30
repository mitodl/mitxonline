# 21. Program refund leaves the program certificate in force

**Status:** Confirmed
**Model:** Certificates.tla (`cert`)
**Properties:** InvProgCertImpliesVerifiedProgram
**Code:** program refund path

## What happens

The program certificate stays valid after the program enrollment is downgraded.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar cert
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Revoke the program certificate on program downgrade.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from courses.models import ProgramCertificate
from courses.factories import ProgramCertificateFactory
u = UserFactory.create()
c = CourseFactory.create(); prog = mk_program(c)
order = buy_program(u, prog)
ProgramCertificateFactory.create(user=u, program=prog)
refund(order)
print(ProgramCertificate.objects.filter(user=u, program=prog).exists())
```

**Bug:** the certificate remains.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** The program certificate still exists after the program refund.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 who bought a program and holds a program certificate.

1. As L1, buy the program and complete it (or issue a certificate in admin > Program certificates).
2. Refund the program order with *Perform unenrolls* checked.
3. Open the program certificate in admin.

**Expected:** The program certificate is revoked.
**Actual (issue):** It is still valid.

## Production data

Read-only counts from production on 2026-11-24. 1,746 of 13,003 unrevoked program certificates belong to a program enrollment in audit mode, and 4 have none. This is consistent with the issue, but a program enrollment can also be audit for other reasons.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
