# 15. Managed (SSO) contracts ignore `max_learners`

**Status:** Confirmed gap
**Model:** B2BSeatsCodes.tla (`seats`)
**Properties:** InvWithinCap (`Managed`)
**Code:** `b2b` `add_user_contracts`, `reconcile_all_user_contracts`

## What happens

The docstring says the cap is enforced at login, but neither function calls `is_full()`, so members can exceed the cap.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar seats
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Call `is_full()` in both paths, or correct the docstring.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

```python
from b2b.factories import ContractPageFactory
from b2b.models import UserOrganization
contract = ContractPageFactory.create(membership_type="managed", max_learners=1)
org = contract.organization
for u in [UserFactory.create() for _ in range(3)]:
    UserOrganization.objects.create(user=u, organization=org)
    org.add_user_contracts(u)
print(contract.get_learners().count(), contract.max_learners, contract.is_full())
org.reconcile_all_user_contracts()
```

**Expected:** at most `max_learners` members. **Bug:** all three are added. Through the app: sign in as three users of one managed organization.

The executable version is in `repro_test.py`.

## Test result

**Reproduced.** Three users join a managed contract with `max_learners=1`; `get_learners().count()` is 3.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** A managed contract with `max_learners` set to 1 (Wagtail CMS > the contract page); an organization with three users.

1. Set the contract's maximum learners to 1.
2. Have three organization members log in (or run an organization sync).
3. Open the contract's learners list.

**Expected:** Only one learner is added.
**Actual (issue):** All three are members, so the limit is ignored.

## Production data

Read-only counts from production on 2026-11-24. All 25 managed contracts have no learner cap, and no contract has more learners than `max_learners`, so the missing check cannot be hit with current data.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
