# 6. Inactive program enrollment can become verified

**Status:** Confirmed
**Model:** Enrollment.tla (`enrollment`)
**Properties:** ActNoUpgradeOfInactiveProgram
**Code:** `courses/api.py` `upgrade_program_enrollment_if_eligible`

## What happens

The function has no check that the program enrollment is active. An unenrolled learner's record can be upgraded to verified.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar enrollment
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Add an `active` guard.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
c = CourseFactory.create(); run = mk_run(course=c); prog = mk_program(c)
buy_run(u, run)
pe = courses_api.create_program_enrollments(u, [prog])[0]
pe.active = False; pe.save()                              # learner left the program
courses_api.upgrade_program_enrollment_if_eligible(pe)
pe.refresh_from_db(); print(pe.enrollment_mode, pe.active)
```

**Expected:** an inactive enrollment is not upgraded.
**Bug:** `enrollment_mode` becomes `verified`.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** An inactive program enrollment ends as `('verified', False)` when `upgrade_program_enrollment_if_eligible` is called directly. The periodic job may filter inactive rows before it gets there; that path was not tested.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a program with one course; L1 holding a verified enrollment in it.

1. Enroll L1 in the program, then unenroll L1 from the program so the enrollment is inactive.
2. Run the upgrade command (`upgrade_eligible_program_enrollments`) or wait for the scheduled job.
3. Open the program enrollment in admin.

**Expected:** The inactive enrollment is left alone.
**Actual (issue):** The mode changes to `verified` while inactive. The scheduled job may filter inactive rows, so engineer help may be needed to call the function directly.

## Production data

Read-only counts from production on 2026-11-24. 8 of 14,299 inactive program enrollments have mode `verified`. This is the state the issue describes. I did not check whether any of them was upgraded after becoming inactive.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
