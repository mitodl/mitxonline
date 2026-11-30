# 12. Joining a contract does not tag already-verified enrollments

**Status:** Design question
**Model:** B2BContract.tla (`b2b`)
**Properties:** ActNoLostRunEntitlement
**Code:** `b2b` membership creation; `courses/api.py`

## What happens

Enrollments that were already verified when the learner joined stay untagged. A later refund of the paid order downgrades them despite contract membership.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar b2b
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Tag existing verified enrollments on join, or check membership at refund time.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from b2b.factories import ContractPageFactory
u = UserFactory.create()
contract = ContractPageFactory.create(membership_type="managed")
run = mk_run(); run.b2b_contracts.add(contract)
order = buy_run(u, run)                                   # already verified before joining
u.b2b_contracts.add(contract)                             # join afterwards
print(CourseRunEnrollment.objects.get(user=u, run=run).b2b_contract)   # None: not tagged
refund(order)
show(u, run)
```

**Expected:** membership protects the seat. **Bug:** the untagged enrollment is downgraded.

The executable version is in `repro_test.py`.

## Test result

**Behavior reproduced, bug unclear.** A learner who joins a contract after buying is untagged, and the refund downgrades the run. Joining a contract does not by itself grant verified, so whether this is a bug depends on policy.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1; a contract whose runs include run R; a priced product on R.

1. As L1, buy R before joining the contract (verified, untagged).
2. Add L1 to the contract (organization sync or admin).
3. Open the enrollment in admin and note the contract field is empty.
4. Refund the order for R with *Perform unenrolls* checked.

**Expected:** Membership protects the seat.
**Actual (issue):** R is downgraded to audit. Joining a contract alone does not grant verified, so confirm the rule before filing.

## Production data

Read-only counts from production on 2026-11-24. 1,684 active verified untagged enrollments are in runs that belong to some contract. Only 1 belongs to a user who is a member of a contract that includes the run. 9 audit refunded untagged enrollments are in contract runs, and none belongs to a member. By comparison 48,987 verified enrollments in contract runs are tagged.

PR history: #3944 introduced the tag and #4079 deliberately allows buying a contract run as a public purchase, which stays untagged. #4114 upgrades audit enrollments when a learner joins a contract and skips verified ones on purpose. No PR or commit covers a refund after joining. Treat this as a design question: it is a bug only if refunded members should keep contract access.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
