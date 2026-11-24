# 24. Program certificates are never re-validated after issue

**Status:** Possibly intended
**Model:** Certificates.tla (`cert`)
**Properties:** InvProgCertBacked
**Code:** program certificate issue

## What happens

Once issued, nothing re-checks whether the underlying requirements still hold.

## Reproduce

```bash
bash docs/tla/run_tlc.sh /path/to/tla2tools.jar cert
```

TLC reports the violated property above and prints the shortest sequence of steps that reaches it.

## Suggested direction

Confirm intent. Related to issues 21 and 22.

## Reproduce in the app or Django shell

Load the helpers once per shell (see [README](README.md#shell-setup)):

```python
exec(open("docs/tla/issues/repro_helpers.py").read()); mock_edx()
```

Same setup as issue 22, then change the learner's requirement state (unenroll from a required course) and run `courses_api.generate_missing_program_certificates` or the program certificate cron. **Observed:** nothing re-checks the issued `ProgramCertificate`.

The executable version is in `repro_test.py`.

## Test result

**Supported by 21 and 22.** No test of its own. Both setups show nothing re-validates an issued program certificate. Whether that is intended is open.

Run on `main` at `a6b2430b` in the `web` container on 2026-11-23.

## Steps for QA

Setup and account types are in the [QA guide](QA_GUIDE.md).

**Preconditions:** Learner L1 with a program certificate.

1. Unenroll L1 from a required course, or revoke a course certificate.
2. Run the program certificate job.
3. Open the program certificate.

**Expected:** Decide whether program certificates must be re-checked.
**Actual (issue):** The certificate stays. No separate test.

## Caveat

The model is an abstraction of the code. Confirm the trace in the source before changing behavior.
