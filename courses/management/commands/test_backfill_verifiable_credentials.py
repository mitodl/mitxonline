"""Tests for the backfill_verifiable_credentials management command."""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from courses.factories import (
    CourseRunCertificateFactory,
    CourseRunFactory,
    ProgramCertificateFactory,
    ProgramFactory,
)

pytestmark = [pytest.mark.django_db]


def _signed(payload):
    return {**payload, "proof": {"type": "DataIntegrityProof"}}


@pytest.fixture
def signer(mocker):
    """Stand in for the signing service"""
    return mocker.patch(
        "courses.api.request_verifiable_credential", side_effect=_signed
    )


def _call(*args):
    """Run the command and return everything it wrote to stdout and stderr"""
    out = StringIO()
    call_command("backfill_verifiable_credentials", *args, stdout=out, stderr=out)
    return out.getvalue()


def _run(certificate, *extra_args):
    """Execute the command for one certificate, selected by uuid"""
    return _call("--uuid", str(certificate.uuid), "--execute", *extra_args)


def test_creates_missing_credential(signer, make_certificate, mock_certificate_page):
    """A certificate without a credential gets one"""
    mock_certificate_page()
    certificate = make_certificate(with_credential=False)

    output = _run(certificate)

    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["proof"]
    assert "Backfilled" in output


def test_existing_credential_is_skipped_without_force(
    signer, make_certificate, mock_certificate_page
):
    """Without --force an existing credential is left alone"""
    mock_certificate_page()
    certificate = make_certificate()

    output = _run(certificate)

    signer.assert_not_called()
    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["old"] is True
    assert "already has a verifiable credential" in output
    assert "Backfilled" not in output


def test_force_replaces_existing_credential(
    signer, make_certificate, mock_certificate_page
):
    """--force replaces an existing credential with a newly signed one"""
    mock_certificate_page()
    certificate = make_certificate()

    output = _run(certificate, "--force")

    certificate.refresh_from_db()
    assert "old" not in certificate.verifiable_credential.credential_data
    assert certificate.verifiable_credential.credential_data["proof"]
    assert "Backfilled" in output


def test_force_keeps_existing_credential_when_page_not_eligible(
    signer, make_certificate, mock_certificate_page
):
    """--force doesn't delete a credential it can't replace"""
    mock_certificate_page(eligible=False)
    certificate = make_certificate()

    output = _run(certificate, "--force")

    signer.assert_not_called()
    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["old"] is True
    assert "skipped" in output
    assert "Backfilled" not in output


def test_force_keeps_existing_credential_when_signing_fails(
    signer, make_certificate, mock_certificate_page
):
    """--force fails the run and doesn't delete a credential it couldn't replace"""
    mock_certificate_page()
    certificate = make_certificate()
    signer.side_effect = RuntimeError("signer down")

    with pytest.raises(CommandError, match="Failed to backfill 1 of 1"):
        _run(certificate, "--force")

    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["old"] is True


def test_force_creates_credential_when_certificate_has_none(
    signer, make_certificate, mock_certificate_page
):
    """--force on a certificate with no credential just creates one"""
    mock_certificate_page()
    certificate = make_certificate(with_credential=False)

    output = _run(certificate, "--force")

    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["proof"]
    assert "Attempting to replace" not in output
    assert "Backfilled" in output


def test_dry_run_changes_nothing(signer, make_certificate, mock_certificate_page):
    """Without --execute the command only lists what it would process"""
    mock_certificate_page()
    certificate = make_certificate()

    output = _call("--uuid", str(certificate.uuid), "--force")

    signer.assert_not_called()
    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["old"] is True
    assert "DRY RUN" in output
    assert "Backfilled" not in output


@pytest.mark.parametrize("ids", ["", ",", " ", " , "])
def test_requires_ids_or_uuid(ids):
    """Without a usable --ids or --uuid the command fails"""
    with pytest.raises(CommandError, match="either --ids or --uuid"):
        call_command(
            "backfill_verifiable_credentials",
            "--type",
            "program",
            "--ids",
            ids,
            "--execute",
        )


def test_ids_without_type_fails():
    """--ids without --type would select nothing, so the command fails instead"""
    with pytest.raises(CommandError, match="--type"):
        call_command(
            "backfill_verifiable_credentials",
            "--ids",
            "some-program",
            "--execute",
        )


def test_unknown_uuid_fails():
    """A --uuid that matches no certificate fails instead of exiting cleanly"""
    with pytest.raises(CommandError, match="No certificate found"):
        call_command(
            "backfill_verifiable_credentials",
            "--uuid",
            "00000000-0000-0000-0000-000000000000",
            "--execute",
        )


def test_malformed_uuid_is_a_usage_error():
    """A --uuid that is not a UUID is rejected as a usage error, not a traceback"""
    with pytest.raises(CommandError, match="invalid UUID"):
        call_command(
            "backfill_verifiable_credentials",
            "--uuid",
            "not-a-uuid",
            "--execute",
        )


def test_failed_certificate_does_not_stop_the_rest_but_fails_the_run(
    signer, mock_certificate_page, program_selection
):
    """Every certificate is attempted; if any fail, the command raises at the end"""
    mock_certificate_page()

    def fail_first(payload):
        if signer.call_count == 1:
            msg = "signer down"
            raise RuntimeError(msg)
        return _signed(payload)

    signer.side_effect = fail_first
    err = StringIO()

    with pytest.raises(CommandError, match="Failed to backfill 1 of 2"):
        call_command(
            "backfill_verifiable_credentials",
            "--type",
            "program",
            "--ids",
            program_selection["program"].readable_id,
            "--execute",
            stdout=StringIO(),
            stderr=err,
        )

    assert signer.call_count == 2
    assert "Failed to backfill certificate" in err.getvalue()
    assert "signer down" in err.getvalue()
    for certificate in program_selection["targets"]:
        certificate.refresh_from_db()
    credentials = [c.verifiable_credential for c in program_selection["targets"]]
    assert sum(credential is not None for credential in credentials) == 1


def test_failing_signer_is_still_throttled(
    mocker, signer, make_certificate, mock_certificate_page
):
    """--sleep runs after a failed certificate too, so a down signer isn't hammered"""
    mock_certificate_page()
    sleep = mocker.patch(
        "courses.management.commands.backfill_verifiable_credentials.time.sleep"
    )
    signer.side_effect = RuntimeError("signer down")

    with pytest.raises(CommandError, match="Failed to backfill 1 of 1"):
        _run(make_certificate(with_credential=False), "--sleep", "5")

    sleep.assert_called_once_with(5.0)


def test_negative_sleep_fails(make_certificate):
    """A negative --sleep is rejected up front instead of failing every certificate"""
    with pytest.raises(CommandError, match="--sleep"):
        _call("--uuid", str(make_certificate().uuid), "--sleep", "-1")


@pytest.fixture
def program_selection():
    """Certificates for the program being backfilled, plus ones that must be left alone"""
    program = ProgramFactory.create()
    return {
        "program": program,
        "targets": ProgramCertificateFactory.create_batch(2, program=program),
        "others": [
            ProgramCertificateFactory.create(),
            CourseRunCertificateFactory.create(),
        ],
    }


def _run_by_ids(courseware_type, *ids, execute=False):
    args = ["--type", courseware_type, "--ids", ",".join(ids)]
    return _call(*args, "--execute") if execute else _call(*args)


def test_program_ids_backfills_only_that_programs_certificates(
    signer, mock_certificate_page, program_selection
):
    """--type program --ids processes every certificate of the named program and no others"""
    mock_certificate_page()

    _run_by_ids("program", program_selection["program"].readable_id, execute=True)

    for certificate in program_selection["targets"]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential.credential_data["proof"]
    for certificate in program_selection["others"]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential is None
    assert signer.call_count == len(program_selection["targets"])


def test_program_ids_accepts_several_programs(
    signer, mock_certificate_page, program_selection
):
    """A comma-separated --ids list selects the certificates of every program in it"""
    mock_certificate_page()
    other_program_certificate, course_run_certificate = program_selection["others"]

    _run_by_ids(
        "program",
        program_selection["program"].readable_id,
        other_program_certificate.program.readable_id,
        execute=True,
    )

    for certificate in [*program_selection["targets"], other_program_certificate]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential.credential_data["proof"]
    course_run_certificate.refresh_from_db()
    assert course_run_certificate.verifiable_credential is None
    assert signer.call_count == len(program_selection["targets"]) + 1


def test_program_ids_dry_run_lists_but_does_not_change_certificates(
    signer, program_selection
):
    """Without --execute the named program's certificates are listed, not changed, and no others are listed"""
    output = _run_by_ids("program", program_selection["program"].readable_id)

    signer.assert_not_called()
    for certificate in program_selection["targets"]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential is None
        assert f"DRY RUN -- Would backfill certificate {certificate}" in output
    for certificate in program_selection["others"]:
        assert str(certificate) not in output
    assert "Backfilled" not in output


@pytest.fixture
def course_selection():
    """Certificates for the course run being backfilled, plus ones that must be left alone"""
    course_run = CourseRunFactory.create()
    return {
        "course_run": course_run,
        "targets": CourseRunCertificateFactory.create_batch(2, course_run=course_run),
        "others": [
            CourseRunCertificateFactory.create(),
            # Another run of the same course must not be selected either
            CourseRunCertificateFactory.create(course_run__course=course_run.course),
            ProgramCertificateFactory.create(),
        ],
    }


def test_course_ids_backfills_only_that_course_runs_certificates(
    signer, mock_certificate_page, course_selection
):
    """--type course --ids processes every certificate of the named course run and no others"""
    mock_certificate_page()

    _run_by_ids("course", course_selection["course_run"].courseware_id, execute=True)

    for certificate in course_selection["targets"]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential.credential_data["proof"]
    for certificate in course_selection["others"]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential is None
    assert signer.call_count == len(course_selection["targets"])


def test_course_ids_accepts_several_course_runs(
    signer, mock_certificate_page, course_selection
):
    """A comma-separated --ids list selects the certificates of every run in it"""
    mock_certificate_page()
    other_run_certificate = course_selection["others"][0]
    untouched = course_selection["others"][1:]

    _run_by_ids(
        "course",
        course_selection["course_run"].courseware_id,
        other_run_certificate.course_run.courseware_id,
        execute=True,
    )

    for certificate in [*course_selection["targets"], other_run_certificate]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential.credential_data["proof"]
    for certificate in untouched:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential is None
    assert signer.call_count == len(course_selection["targets"]) + 1


def test_course_ids_dry_run_lists_but_does_not_change_certificates(
    signer, course_selection
):
    """Without --execute the named run's certificates are listed, not changed, and no others are listed"""
    output = _run_by_ids("course", course_selection["course_run"].courseware_id)

    signer.assert_not_called()
    for certificate in course_selection["targets"]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential is None
        assert f"DRY RUN -- Would backfill certificate {certificate}" in output
    for certificate in course_selection["others"]:
        assert str(certificate) not in output
    assert "Backfilled" not in output


def _known_id(courseware_type, selection):
    if courseware_type == "program":
        return selection["program"].readable_id
    return selection["course_run"].courseware_id


def _call_split(*args):
    """Run the command and return (stdout, stderr)"""
    out, err = StringIO(), StringIO()
    call_command("backfill_verifiable_credentials", *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


@pytest.mark.parametrize(
    ("courseware_type", "selection_fixture"),
    [("program", "program_selection"), ("course", "course_selection")],
)
def test_ids_all_unknown_fails_and_names_the_ids(
    request, signer, courseware_type, selection_fixture
):
    """If no id matches, the command fails and lists every unknown id on stderr"""
    selection = request.getfixturevalue(selection_fixture)
    err = StringIO()

    with pytest.raises(CommandError, match=f"matched a {courseware_type}"):
        call_command(
            "backfill_verifiable_credentials",
            "--type",
            courseware_type,
            "--ids",
            "nope+1,nope+2",
            "--execute",
            stderr=err,
        )

    assert "nope+1, nope+2" in err.getvalue()
    signer.assert_not_called()
    for certificate in selection["targets"] + selection["others"]:
        certificate.refresh_from_db()
        assert certificate.verifiable_credential is None


@pytest.mark.parametrize(
    ("courseware_type", "selection_fixture"),
    [("program", "program_selection"), ("course", "course_selection")],
)
def test_ids_some_unknown_are_reported_and_the_rest_processed(
    request, signer, courseware_type, selection_fixture
):
    """Unknown ids are listed once on stderr; the known id's certificates are still processed"""
    selection = request.getfixturevalue(selection_fixture)
    known = _known_id(courseware_type, selection)

    out, err = _call_split("--type", courseware_type, "--ids", f"{known},typo,typo")

    assert err.count("typo") == 1
    assert known not in err
    for certificate in selection["targets"]:
        assert f"DRY RUN -- Would backfill certificate {certificate}" in out
    for certificate in selection["others"]:
        assert str(certificate) not in out


@pytest.mark.parametrize("courseware_type", ["program", "course"])
def test_ids_matching_a_record_without_certificates_is_not_an_error(
    signer, courseware_type
):
    """An existing program or course run with no certificates is matched: no warning, nothing processed, exit 0"""
    record = (
        ProgramFactory.create().readable_id
        if courseware_type == "program"
        else CourseRunFactory.create().courseware_id
    )

    out, err = _call_split("--type", courseware_type, "--ids", record, "--execute")

    assert (out, err) == ("", "")
    signer.assert_not_called()


def test_program_ids_ignore_spaces_around_ids(signer, program_selection):
    """Spaces after the commas do not stop a later id from matching"""
    other_program = ProgramFactory.create()
    other_certificate = ProgramCertificateFactory.create(program=other_program)
    ids = f"{program_selection['program'].readable_id}, {other_program.readable_id}"

    output = _run_by_ids("program", ids)

    for certificate in [*program_selection["targets"], other_certificate]:
        assert f"DRY RUN -- Would backfill certificate {certificate}" in output
