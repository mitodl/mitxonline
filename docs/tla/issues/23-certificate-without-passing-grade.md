# 23. Certificate stays in force without a passing grade

**Status:** Confirmed
**Model:** Certificates.tla (`cert`)
**Properties:** InvCertMatchesGrade
**Code:** `process_course_run_grade_certificate`

## What happens

An admin override without `should_force_pass`, or an edX regrade to a nonzero failing grade, does not delete the certificate.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar cert
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Delete or revoke when the effective grade no longer passes.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from courses.models import CourseRunCertificate
u = UserFactory.create()
run = mk_run()
buy_run(u, run)
grade = CourseRunGradeFactory.create(user=u, course_run=run, grade=0.9, passed=True, set_by_admin=False)
courses_api.process_course_run_grade_certificate(grade, should_force_create=True)
courses_api.override_user_grade(u, 0.4, "F", run.courseware_id, should_force_pass=False)
grade.refresh_from_db()
courses_api.process_course_run_grade_certificate(grade)
print(CourseRunCertificate.objects.filter(user=u, course_run=run).exists())
```

Only a grade of exactly `0.0` triggers deletion, so `0.4` leaves the certificate. Through the app: staff override a grade in Django admin.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** After an override to 0.4 without `should_force_pass` and reprocessing, the certificate still exists.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with a passing grade and a certificate.

1. Open admin > Course run grades, open L1's grade and set it to 0.4 as an override without *force pass*.
2. Run the certificate job (`generate_course_certificates`, or wait for the schedule).
3. Check L1's certificate.

**Expected:** The certificate is removed or revoked.
**Actual (issue):** The certificate remains.

## Production data

Read-only counts from production on 2026-11-24. Of 401,348 unrevoked course certificates, 26,722 have a grade that is not passed and 9 have no grade row. An admin forced pass would also look like this, so the count is an upper bound.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
