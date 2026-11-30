# 22. Revoking a course certificate does not touch an issued program certificate

**Status:** Confirmed
**Model:** Certificates.tla (`cert`)
**Properties:** InvProgCertNotOnRevokedCourseCert
**Code:** certificate revoke

## What happens

The program certificate was issued from the course certificate but is not re-evaluated after revocation.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar cert
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Re-check program certificates on course certificate revoke.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from courses.models import ProgramCertificate
from courses.factories import ProgramCertificateFactory
u = UserFactory.create()
c = CourseFactory.create(); run = mk_run(course=c); prog = mk_program(c)
CourseRunCertificateFactory.create(user=u, course_run=run)
ProgramCertificateFactory.create(user=u, program=prog)
courses_api.manage_course_run_certificate_access(u, run.courseware_id, True)   # revoke
print(ProgramCertificate.objects.filter(user=u, program=prog).exists())
```

**Bug:** the program certificate is untouched.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** Revoking the course certificate leaves the program certificate.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with a course certificate and a program certificate that depends on it.

1. Open the course run certificate in admin and mark it revoked.
2. Open the program certificate in admin.

**Expected:** The program certificate is re-checked.
**Actual (issue):** The program certificate is unchanged.

## Production data

Read-only counts from production on 2026-11-24. 0 of 13,003 unrevoked program certificates belong to a user with a revoked course certificate and no active one in that program. There are 179 revoked course certificate pairs in total. Not occurring in current data.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
