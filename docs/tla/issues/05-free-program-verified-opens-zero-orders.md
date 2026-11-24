# 5. Free verified program enrollment enables $0 orders for more runs

**Status:** Depends on program requirement configuration
**Model:** Enrollment.tla (`enrollment`)
**Properties:** InvProgVerifiedBacked
**Code:** `courses/api.py` `upgrade_program_enrollment_if_eligible`

## What happens

A verified program enrollment obtained without payment can be used to enroll in further runs through $0 orders. Whether this is reachable depends on how program requirements are configured in production.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar enrollment
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Confirm the configuration. If reachable, require the program upgrade to be backed by a paid order.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
c = CourseFactory.create()
run = mk_run(course=c)
prog = mk_program(c)
courses_api.create_program_enrollments(u, [prog])         # audit
buy_run(u, run)                                           # verified run satisfies the requirement tree
pe = ProgramEnrollment.objects.get(user=u, program=prog)
courses_api.upgrade_program_enrollment_if_eligible(pe)
show(u, prog)
```

Then create more runs in the same program and enroll through the `$0` verified-program order path (`ecommerce.api.create_verified_program_course_run_order`). Whether this is reachable in production depends on the program's requirement tree.

The executable version is in `repro_test.py`.

## Test result

**Not tested.** Needs a program requirement tree and the periodic `upgrade_eligible_program_enrollments` job; not built.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a program whose requirement tree can be met by verified runs; the periodic *upgrade eligible program enrollments* job. Needs an engineer to run `upgrade_eligible_program_enrollments`.

1. Enroll L1 in the program as audit.
2. Give L1 a verified enrollment in enough courses to meet the requirements (for example, through enrollment codes or $0 orders).
3. Run the upgrade command.
4. Check the program enrollment mode, then try to enroll L1 in further program runs through the $0 program order path.

**Expected:** Only paid learners get a verified program enrollment.
**Actual (issue):** L1 becomes verified in the program and gets more verified runs without paying. **Not tested:** depends on the program configuration.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
