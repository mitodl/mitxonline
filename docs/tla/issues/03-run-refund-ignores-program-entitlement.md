# 3. Run refund ignores entitlement from a paid program

**Status:** Confirmed
**Model:** Enrollment.tla (`enrollment`)
**Properties:** ActNoLostEntitlement
**Code:** `ecommerce/api.py` `downgrade_learner_from_order`

## What happens

Refunding a run order downgrades the run even when the learner holds a paid program that includes that run. The learner loses a seat they are still entitled to.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar enrollment
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Before downgrading, check whether any paid program or contract still covers the run.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
u = UserFactory.create()
course = CourseFactory.create()
run = mk_run(course=course)
prog = mk_program(course)
buy_program(u, prog)
order = buy_run(u, run)                        # separate direct purchase of the same run
refund(order)                                  # refund the run order only
show(u, run, prog)
```

**Expected:** the run stays verified through the paid program.
**Bug:** the run is downgraded to audit.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** The directly bought run goes to `audit` although the learner holds a paid program covering it.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a course with a run, and a program containing that course.

1. As L1, buy the program.
2. As L1, also buy the run directly.
3. As a superuser, refund only the run order with *Perform unenrolls* checked.
4. Check the run's enrollment mode.

**Expected:** The run stays verified through the paid program.
**Actual (issue):** The run drops to audit.

## Production data

Read-only counts from production on 2026-11-24. The exposure exists, because verified enrollments in runs that a paid program also covers are common. I did not measure how many run refunds have already hit a learner who also holds a paid program that includes the run.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
