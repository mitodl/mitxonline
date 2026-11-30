# 13. Contract access outlives membership

**Status:** Design question
**Model:** B2BContract.tla (`b2b`)
**Properties:** InvNoStaleContractAccess, InvTaggedAccessHasMembership
**Code:** `b2b` leave and org sync

## What happens

Leaving the org or a SCIM/Keycloak sync deletes membership rows. Nothing changes the enrollments the contract granted, so the learner keeps verified access.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar b2b
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Decide the policy: keep access, or downgrade on membership removal.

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
u.b2b_contracts.add(contract)
enroll(u, run, mode="verified")
CourseRunEnrollment.objects.filter(user=u, run=run).update(b2b_contract=contract)
contract.organization.remove_user_contracts(u)            # what leave or SCIM sync does
show(u, run)
```

**Observed:** the enrollment stays verified and tagged. Decide whether that is the intended policy.

The executable version is in `repro_test.py`.

## Test result

**Observed.** After `remove_user_contracts` the enrollment stays verified and tagged. Whether that is intended is a policy question.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 in a managed contract with a verified, contract-tagged enrollment.

1. Enroll L1 in the contract's run as verified.
2. Remove L1 from the organization (SCIM removal or admin).
3. Check L1's enrollment in admin.

**Expected:** Decide the policy. This is the question.
**Actual (issue):** The enrollment stays verified and tagged after membership is gone.

## Production data

Read-only counts from production on 2026-11-24. 215 of 49,084 active contract-tagged enrollments belong to a user who is not a member of the tagging contract.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
