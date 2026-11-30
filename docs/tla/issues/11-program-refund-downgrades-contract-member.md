# 11. Program refund downgrades a contract member's top-level program enrollment

**Status:** Confirmed
**Model:** B2BContract.tla (`b2b`)
**Properties:** ActNoLostEntitlement
**Code:** `courses/api.py` program downgrade

## What happens

Only the nested-program and run queries check `b2b_contract`. The top-level program enrollment query does not, so a contract member loses verified status on refund.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar b2b
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Apply the `b2b_contract` exclusion to the top-level query.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from b2b.factories import ContractPageFactory
u = UserFactory.create()
contract = ContractPageFactory.create(membership_type="managed")
c = CourseFactory.create(); run = mk_run(course=c); run.b2b_contracts.add(contract)
prog = mk_program(c)
u.b2b_contracts.add(contract)
order = buy_program(u, prog)
CourseRunEnrollment.objects.filter(user=u, run=run).update(b2b_contract=contract)
refund(order)
show(u, run, prog)
```

**Expected:** the member keeps verified status through the contract.
**Bug:** the run is left alone (the run query filters `b2b_contract__isnull`) but the top-level `ProgramEnrollment` is downgraded to audit. If the `update` raises, check the field name on `CourseRunEnrollment`.

The executable version is in `repro_test.py`.

## Test result

**Behavior reproduced, bug unclear.** After refunding a program the member bought, the program enrollment is `audit`. The test only put a run, not the program, under the contract, and the member did buy the program, so this may be correct. Needs a decision on what a contract covers.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 who is a member of a contract; a program the contract's run belongs to.

1. Add L1 to the contract and enroll L1 in the contract's run (it is tagged with the contract).
2. As L1, buy the program.
3. Refund the program order with *Perform unenrolls* checked.
4. Check the program enrollment and the run enrollment.

**Expected:** The program enrollment follows the contract rules for members.
**Actual (issue):** The run is left alone, but the program enrollment is audit. Because L1 paid for the program, this may be correct. Confirm the rule before filing.

## Production data

Read-only counts from production on 2026-11-24. Only 8 program enrollments have mode `audit` with `change_status=refunded`. None of those learners has a contract-tagged run enrollment in the program or belongs to any contract, so no occurrence was found. All 100 contracts are free (no price or a price of zero), so a contract member holds no paid seat to protect. A later change to an enrollment may have overwritten the refund trace.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
