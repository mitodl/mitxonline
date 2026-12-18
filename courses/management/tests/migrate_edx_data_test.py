"""Tests for the migrate_edx_data management command"""

import json
import ssl
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO

import pymysql
import pytest
import reversion
from django.core.management import call_command
from django.core.management.base import CommandError
from mitol.common.utils.datetime import now_in_utc

from cms.factories import CourseIndexPageFactory, SignatoryPageFactory
from cms.models import CourseIndexPage
from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.factories import (
    CourseFactory,
    CourseRunCertificateFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    CourseRunGradeFactory,
    ProgramCertificateFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from courses.management.commands import migrate_edx_data
from courses.management.commands.migrate_edx_data import (
    MIGRATION_SCHEMA,
    Command,
    _warehouse_datetime,
    _warehouse_list,
)
from courses.models import (
    Course,
    CourseRun,
    CourseRunCertificate,
    CourseRunEnrollment,
    CourseRunGrade,
    CourseRunGradeAudit,
    ProgramCertificate,
    ProgramEnrollment,
)
from ecommerce.constants import (
    DISCOUNT_TYPE_PERCENT_OFF,
)
from ecommerce.factories import (
    OneTimeDiscountFactory,
    ProductFactory,
    SetLimitDiscountFactory,
    UnlimitedUseDiscountFactory,
)
from ecommerce.models import Order, OrderStatus
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.factories import UserFactory
from users.models import LegalAddress, User, UserProfile

pytestmark = pytest.mark.django_db


class FakeCursor:
    """Minimal stand-in for a pymysql DB-API cursor."""

    def __init__(self, columns, rows, executed):
        self.description = [(col,) for col in columns]
        self._rows = rows
        self._offset = 0
        self._executed = executed

    def execute(self, query, args=None):
        """Record the query - the fake cursor already has its rows in memory."""
        self._executed.append((query, args))

    def fetchmany(self, size):
        """Return the next slice of rows, matching the DB-API contract."""
        batch = self._rows[self._offset : self._offset + size]
        self._offset += size
        return batch


class FakeConnection:
    """Minimal stand-in for a pymysql DB-API connection."""

    def __init__(self, columns, rows):
        self._columns = columns
        self._rows = rows
        self.executed = []

    def cursor(self):
        """Return a fresh fake cursor over the same fixed rows."""
        return FakeCursor(self._columns, self._rows, self.executed)


@pytest.fixture
def starrocks_settings(settings):
    """Read the migration tables from StarRocks"""
    settings.STARROCKS_HOST = "starrocks.example.com"
    settings.STARROCKS_USER = "reader"
    return settings


@pytest.mark.parametrize("setting", ["STARROCKS_HOST", "STARROCKS_USER"])
def test_connect_requires_starrocks_settings(starrocks_settings, mocker, setting):
    """The command refuses to connect to StarRocks without a host and user"""
    setattr(starrocks_settings, setting, None)
    connect = mocker.patch.object(migrate_edx_data.pymysql, "connect")

    with pytest.raises(CommandError, match=setting):
        Command()._connect_to_warehouse()  # noqa: SLF001

    connect.assert_not_called()


def test_connect_uses_starrocks_settings(settings, mocker):
    """The connection is opened from the STARROCKS_* settings"""
    settings.STARROCKS_HOST = "starrocks.example.com"
    settings.STARROCKS_PORT = 9030
    settings.STARROCKS_USER = "reader"
    settings.STARROCKS_PASSWORD = "secret"  # noqa: S105
    connect = mocker.patch.object(migrate_edx_data.pymysql, "connect")

    assert Command()._connect_to_warehouse() == connect.return_value  # noqa: SLF001

    connect.assert_called_once_with(
        host="starrocks.example.com",
        port=9030,
        user="reader",
        password="secret",  # noqa: S106
        ssl=mocker.ANY,
        cursorclass=pymysql.cursors.SSCursor,
        init_command="SET time_zone = '+00:00', query_timeout = 86400",
    )


@pytest.mark.usefixtures("starrocks_settings")
def test_connect_verifies_certificate_and_hostname(mocker):
    """The TLS context pymysql builds from the command's arguments checks both
    the chain and the hostname
    """
    connect = mocker.patch.object(migrate_edx_data.pymysql, "connect")

    Command()._connect_to_warehouse()  # noqa: SLF001

    conn = pymysql.connections.Connection(
        **connect.call_args.kwargs, defer_connect=True
    )
    assert conn.ctx.verify_mode == ssl.CERT_REQUIRED
    assert conn.ctx.check_hostname is True


@pytest.mark.usefixtures("starrocks_settings")
def test_course_certificates_query_binds_readable_ids():
    """Course run readable ids are bound as parameters in pymysql's paramstyle,
    and the table is qualified with its catalog and schema
    """
    conn = FakeConnection(columns=[], rows=[])

    Command()._migrate_course_certificates(  # noqa: SLF001
        conn,
        {"courserun_readable_ids": "course-v1:MITx+1+1T2024, course-v1:MITx+2'x"},
    )

    [(query, args)] = conn.executed
    assert (
        f"FROM ol_data_lake_production.{MIGRATION_SCHEMA}.edxorg_to_mitxonline_enrollments "
        in query
    )
    assert "courserun_readable_id IN (%s, %s)" in query
    assert args == ["course-v1:MITx+1+1T2024", "course-v1:MITx+2'x"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('["Jane Doe", "John Roe"]', ["Jane Doe", "John Roe"]),
        (b'["Jane Doe"]', ["Jane Doe"]),
        (None, []),
    ],
)
def test_warehouse_list(value, expected):
    """An array column arrives from StarRocks as JSON text"""
    assert _warehouse_list(value) == expected


def test_get_signatories_reads_the_array_column():
    """signatory_names arrives as JSON text, and matches signatories by name"""
    signatory, _ = SignatoryPageFactory.create_batch(2)

    signatories = Command()._get_signatories(  # noqa: SLF001
        f'["{signatory.name}", " "]', use_default_signatory=False
    )

    assert signatories == [signatory]


def test_create_course_run_reads_warehouse_types():
    """StarRocks sends timestamps naive, in the session's UTC, and booleans as 0 or 1"""
    course = CourseFactory.create()
    row = {
        "courseware_id": "course-v1:MITx+1.00x+1T2024",
        "run_tag": "1T2024",
        "start_date": datetime(2024, 1, 2, 15, 0),  # noqa: DTZ001
        "end_date": datetime(2024, 5, 1, 15, 0),  # noqa: DTZ001
        "enrollment_start": datetime(2023, 12, 1, 15, 0),  # noqa: DTZ001
        "enrollment_end": None,
        "courserun_title": "Run",
        "is_self_paced": 1,
    }

    run, created = Command()._create_course_run(course, row)  # noqa: SLF001

    assert created
    run.refresh_from_db()
    assert run.start_date == datetime(2024, 1, 2, 15, 0, tzinfo=UTC)
    assert run.end_date == datetime(2024, 5, 1, 15, 0, tzinfo=UTC)
    assert run.enrollment_start == datetime(2023, 12, 1, 15, 0, tzinfo=UTC)
    assert run.enrollment_end is None
    assert run.is_self_paced is True


USER_COLUMNS = [
    "user_email",
    "user_full_name",
    "user_address_country",
    "user_address_state",
    "user_address_postal_code",
    "user_address_street_1",
    "user_address_street_2",
    "user_address_city",
    "user_gender",
    "user_birth_year",
]


def _user_row(email, name, country="US"):
    return (
        email,
        name,
        country,
        "MA",
        "02139",
        "1 Main St",
        "",
        "Cambridge",
        None,
        None,
    )


def _break_user(user):
    """Simulate the historical bug's effect: a User row with no
    LegalAddress or UserProfile at all.
    """
    LegalAddress.objects.filter(user=user).delete()
    UserProfile.objects.filter(user=user).delete()


def test_bulk_create_users_returns_real_ids():
    """_bulk_create_users must return objects with real, populated ids -
    bulk_create(ignore_conflicts=True) never sets .pk on its own, on any
    backend, so this only works if the returned rows are re-fetched
    """
    rows = [{"user_email": "new@example.com", "user_full_name": "New User"}]

    created = Command._bulk_create_users(  # noqa: SLF001
        rows, existing_emails=set(), batch_size=100
    )

    assert len(created) == 1
    assert created[0].id is not None
    assert User.objects.get(email="new@example.com").id == created[0].id


def test_migrate_users_creates_legal_address_and_profile():
    """End to end through _migrate_users: new users must actually get
    LegalAddress and UserProfile rows, not just a User row
    """
    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[_user_row("alice@example.com", "Alice A", country="US")],
    )

    Command()._migrate_users(conn, {})  # noqa: SLF001

    user = User.objects.get(email="alice@example.com")
    assert user.legal_address.country == "US"
    assert UserProfile.objects.filter(user=user).exists()


def test_migrate_users_multiple_new_users_in_one_batch():
    """Multiple new users in a single batch must each get their own
    LegalAddress - previously, every user.id was None, so id_row_lookup
    collapsed every entry onto the same None key and only one user's row
    data survived
    """
    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[
            _user_row("alice@example.com", "Alice A", country="US"),
            _user_row("bob@example.com", "Bob B", country="CA"),
        ],
    )

    Command()._migrate_users(conn, {})  # noqa: SLF001

    alice = User.objects.get(email="alice@example.com")
    bob = User.objects.get(email="bob@example.com")
    assert alice.legal_address.country == "US"
    assert bob.legal_address.country == "CA"
    assert UserProfile.objects.filter(user=alice).exists()
    assert UserProfile.objects.filter(user=bob).exists()


def test_migrate_users_skips_existing_emails():
    """A user who already exists in mitxonline must not get a duplicate
    User row, and their existing LegalAddress/UserProfile must be left
    alone
    """
    existing_user = UserFactory.create(email="existing@example.com")
    LegalAddress.objects.filter(user=existing_user).delete()

    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[_user_row(existing_user.email, "Existing User", country="US")],
    )

    Command()._migrate_users(conn, {})  # noqa: SLF001

    assert User.objects.filter(email=existing_user.email).count() == 1
    assert not LegalAddress.objects.filter(user=existing_user).exists()


def test_repair_creates_missing_legal_address_and_profile():
    """A user missing both rows gets both created from the matching edX row"""
    user = UserFactory.create(email="broken@example.com")
    _break_user(user)

    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[_user_row(user.email, "Broken User", country="US")],
    )

    Command()._repair_migrated_user_profiles(conn, {})  # noqa: SLF001

    user.refresh_from_db()
    assert user.legal_address.country == "US"
    assert UserProfile.objects.filter(user=user).exists()


def test_repair_only_backfills_missing_piece():
    """A user missing only UserProfile (LegalAddress already exists) only
    gets UserProfile created - the existing helpers must not touch or
    duplicate the LegalAddress that's already there
    """
    user = UserFactory.create(email="half-broken@example.com")
    user.legal_address.country = "CA"
    user.legal_address.save()
    UserProfile.objects.filter(user=user).delete()

    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[_user_row(user.email, "Half Broken", country="US")],
    )

    Command()._repair_migrated_user_profiles(conn, {})  # noqa: SLF001

    user.refresh_from_db()
    assert user.legal_address.country == "CA"
    assert UserProfile.objects.filter(user=user).exists()


def test_repair_skips_users_with_no_missing_rows():
    """A user who already has both rows is left untouched, even though a
    matching edX row exists for their email
    """
    user = UserFactory.create(email="fine@example.com")
    user.legal_address.country = "MX"
    user.legal_address.save()

    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[_user_row(user.email, "Fine User", country="US")],
    )

    Command()._repair_migrated_user_profiles(conn, {})  # noqa: SLF001

    user.refresh_from_db()
    assert user.legal_address.country == "MX"


def test_repair_leaves_unmatched_user_broken_without_crashing():
    """An affected user with no corresponding row in edxorg_to_mitxonline_users
    (e.g. their edX data was never in that table) is reported as still
    missing, not silently invented from nothing
    """
    user = UserFactory.create(email="no-edx-row@example.com")
    _break_user(user)

    conn = FakeConnection(columns=USER_COLUMNS, rows=[])

    Command()._repair_migrated_user_profiles(conn, {})  # noqa: SLF001

    assert not LegalAddress.objects.filter(user=user).exists()
    assert not UserProfile.objects.filter(user=user).exists()


def test_dry_run_does_not_write():
    """--dry-run must not create any rows, even for a clearly matched user"""
    user = UserFactory.create(email="dry-run@example.com")
    _break_user(user)

    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[_user_row(user.email, "Dry Run User", country="US")],
    )

    Command()._repair_migrated_user_profiles(conn, {"dry_run": True})  # noqa: SLF001

    assert not LegalAddress.objects.filter(user=user).exists()
    assert not UserProfile.objects.filter(user=user).exists()


def test_limit_caps_number_of_users_repaired():
    """--limit caps how many affected users are considered at all, leaving
    the rest broken for a later run
    """
    users = [UserFactory.create(email=f"limited-{i}@example.com") for i in range(3)]
    for user in users:
        _break_user(user)

    conn = FakeConnection(
        columns=USER_COLUMNS,
        rows=[_user_row(user.email, "Limited User", country="US") for user in users],
    )

    Command()._repair_migrated_user_profiles(conn, {"limit": 1})  # noqa: SLF001

    repaired = User.objects.filter(legal_address__isnull=False).count()
    assert repaired == 1


def test_migrate_users_dry_run_creates_no_records(capsys):
    """--dry-run must not create any User/LegalAddress/UserProfile rows"""
    existing_user = UserFactory.create(email="existing@example.com")
    conn = FakeConnection(
        columns=["user_email", "user_full_name"],
        rows=[
            ("new1@example.com", "New One"),
            ("new2@example.com", "New Two"),
            (existing_user.email, "Existing User"),
        ],
    )

    Command()._migrate_users(conn, {"dry_run": True})  # noqa: SLF001

    assert User.objects.count() == 1  # only the pre-existing user
    output = capsys.readouterr().out
    assert "[DRY RUN] Would create 2 users" in output


def test_migrate_users_dry_run_respects_batching(capsys):
    """The dry-run count must accumulate correctly across multiple fetchmany
    batches, not just within a single batch
    """
    conn = FakeConnection(
        columns=["user_email", "user_full_name"],
        rows=[(f"new{i}@example.com", f"New {i}") for i in range(5)],
    )

    Command()._migrate_users(conn, {"dry_run": True, "batch_size": 2})  # noqa: SLF001

    assert User.objects.count() == 0
    output = capsys.readouterr().out
    assert "[DRY RUN] Would create 5 users" in output


def test_migrate_users_dry_run_excludes_existing_usernames(capsys):
    """An incoming email that matches an existing user's username (but not
    their email) would conflict on create, so dry-run must not count it
    """
    UserFactory.create(username="taken@example.com", email="other@example.com")
    conn = FakeConnection(
        columns=["user_email", "user_full_name"],
        rows=[("taken@example.com", "Taken"), ("new@example.com", "New")],
    )

    Command()._migrate_users(conn, {"dry_run": True})  # noqa: SLF001

    assert "[DRY RUN] Would create 1 users" in capsys.readouterr().out


def test_migrate_users_dry_run_matches_emails_case_insensitively(capsys):
    """Email uniqueness ignores case, so dry-run must not count an email that
    differs from an existing user's only by case, or count two case variants
    of one new email twice - including across batches
    """
    UserFactory.create(email="Existing@example.com")
    conn = FakeConnection(
        columns=["user_email", "user_full_name"],
        rows=[
            ("existing@example.com", "Existing"),
            ("New@example.com", "New"),
            ("new@example.com", "New Again"),
        ],
    )

    Command()._migrate_users(conn, {"dry_run": True, "batch_size": 2})  # noqa: SLF001

    assert "[DRY RUN] Would create 1 users" in capsys.readouterr().out


@pytest.mark.usefixtures("starrocks_settings")
def test_platform_users_filter_on_enrollments_in_the_runs():
    """--courserun-readable-ids selects the platform's users enrolled in those
    runs, with the run IDs bound and the limit after the filter
    """
    conn = FakeConnection(columns=[], rows=[])

    Command(stdout=StringIO())._migrate_users(  # noqa: SLF001
        conn,
        {
            "platform": "xpro",
            "courserun_readable_ids": "course-v1:xPRO+A+1T2020, course-v1:xPRO+B+1T2020",
            "limit": 5,
        },
    )

    [(query, params)] = conn.executed
    assert query.endswith(
        f"{MIGRATION_SCHEMA}.mitxonline_migration_users WHERE source = 'xpro' "  # noqa: S608
        "AND source_user_id IN (SELECT source_user_id FROM "
        f"ol_data_lake_production.{MIGRATION_SCHEMA}."
        "mitxonline_migration_course_enrollments WHERE source = 'xpro' "
        "AND courserun_readable_id IN (%s, %s)) LIMIT 5"
    )
    assert params == ["course-v1:xPRO+A+1T2020", "course-v1:xPRO+B+1T2020"]


def test_edxorg_users_reject_courserun_filter():
    """edX.org has no key to select a run's users, so the filter is refused
    before any query runs
    """
    conn = FakeConnection(columns=[], rows=[])

    with pytest.raises(CommandError, match="not available for edxorg users"):
        Command(stdout=StringIO())._migrate_users(  # noqa: SLF001
            conn, {"platform": "edxorg", "courserun_readable_ids": "a"}
        )

    assert conn.executed == []


@pytest.mark.parametrize("letter_grade", ["A", None])
def test_bulk_create_grades_sets_letter_grade(letter_grade):
    """Migrated certificate grades get the edX.org letter grade"""
    user = UserFactory.create()
    run = CourseRunFactory.create()

    Command._bulk_create_grades(  # noqa: SLF001
        [
            {
                "user_mitxonline_id": user.id,
                "courserun_id": run.id,
                "courserungrade_grade": 0.9,
                "courserungrade_is_passing": True,
                "courserungrade_letter_grade": letter_grade,
            }
        ],
        batch_size=10,
    )

    assert (
        CourseRunGrade.objects.get(user=user, course_run=run).letter_grade
        == letter_grade
    )


def test_bulk_create_grades_skips_rows_without_grade():
    """A row with no grade is skipped, and the rest of the batch is created"""
    graded_user, ungraded_user = UserFactory.create_batch(2)
    run = CourseRunFactory.create()

    created = Command._bulk_create_grades(  # noqa: SLF001
        [
            {
                "user_mitxonline_id": user.id,
                "courserun_id": run.id,
                "courserungrade_grade": grade,
                "courserungrade_is_passing": grade is not None,
                "courserungrade_letter_grade": None,
            }
            for user, grade in [(graded_user, 0.9), (ungraded_user, None)]
        ],
        batch_size=10,
    )

    assert created == 1
    assert CourseRunGrade.objects.filter(user=graded_user, course_run=run).exists()
    assert not CourseRunGrade.objects.filter(user=ungraded_user).exists()


def test_course_certificates_report_rows_without_revision():
    """An edX.org row with no certificate page revision still gets its enrollment
    and grade, gets no certificate, and the skip is reported
    """
    user = UserFactory.create()
    run = CourseRunFactory.create()
    stdout = StringIO()
    conn = FakeConnection(
        columns=[
            "user_mitxonline_id",
            "courserun_id",
            "courserunenrollment_enrollment_mode",
            "courserungrade_grade",
            "courserungrade_is_passing",
            "courserungrade_letter_grade",
            "courseruncertificate_created_on",
            "certificate_page_revision_id",
        ],
        rows=[(user.id, run.id, "verified", 0.9, True, "A", datetime.now(UTC), None)],
    )

    Command(stdout=stdout)._migrate_course_certificates(conn, {})  # noqa: SLF001

    assert CourseRunEnrollment.objects.filter(user=user, run=run).exists()
    assert CourseRunGrade.objects.filter(user=user, course_run=run).exists()
    assert not CourseRunCertificate.all_objects.filter(user=user).exists()
    assert "Skipped 1 certificates with no certificate_page_revision_id" in (
        stdout.getvalue()
    )


LETTER_GRADE_COLUMNS = [
    "user_mitxonline_id",
    "courserun_id",
    "courserungrade_letter_grade",
]


def _letter_grade_conn(rows):
    return FakeConnection(
        columns=LETTER_GRADE_COLUMNS,
        rows=[(grade.user_id, grade.course_run_id, letter) for grade, letter in rows],
    )


@pytest.mark.parametrize("blank_letter", [None, ""])
@pytest.mark.parametrize("set_by_admin", [True, False])
def test_backfill_letter_grades_fills_blank_grade(blank_letter, set_by_admin):
    """A grade with no letter grade gets the edX.org letter grade and an audit row,
    whether or not an admin set the grade
    """
    grade = CourseRunGradeFactory.create(
        letter_grade=blank_letter, set_by_admin=set_by_admin
    )

    Command()._backfill_letter_grades(_letter_grade_conn([(grade, "Pass")]), {})  # noqa: SLF001

    grade.refresh_from_db()
    assert grade.letter_grade == "Pass"
    audit = CourseRunGradeAudit.objects.get(course_run_grade=grade)
    assert audit.acting_user is None
    assert audit.data_before["letter_grade"] == blank_letter
    assert audit.data_after["letter_grade"] == "Pass"


@pytest.mark.parametrize(
    ("letter_grade", "set_by_admin"),
    [("B", False), ("A", True)],
)
def test_backfill_letter_grades_keeps_existing_letter_grade(letter_grade, set_by_admin):
    """Grades that already have a letter grade are not changed"""
    grade = CourseRunGradeFactory.create(
        letter_grade=letter_grade, set_by_admin=set_by_admin
    )

    Command()._backfill_letter_grades(_letter_grade_conn([(grade, "Pass")]), {})  # noqa: SLF001

    grade.refresh_from_db()
    assert grade.letter_grade == letter_grade
    assert not CourseRunGradeAudit.objects.filter(course_run_grade=grade).exists()


def test_backfill_letter_grades_matches_user_and_run_pairs():
    """A grade matches only on its own user and run pair, even when its user and its
    run each appear in other rows of the same batch
    """
    run_a, run_b = CourseRunFactory.create_batch(2)
    user_a, user_b = UserFactory.create_batch(2)
    grade_a = CourseRunGradeFactory.create(
        user=user_a, course_run=run_a, letter_grade=None, set_by_admin=False
    )
    grade_b = CourseRunGradeFactory.create(
        user=user_b, course_run=run_b, letter_grade=None, set_by_admin=False
    )
    unmatched = CourseRunGradeFactory.create(
        user=user_a, course_run=run_b, letter_grade=None, set_by_admin=False
    )

    Command()._backfill_letter_grades(  # noqa: SLF001
        _letter_grade_conn([(grade_a, "A"), (grade_b, "C")]), {"batch_size": 10}
    )

    for grade in (grade_a, grade_b, unmatched):
        grade.refresh_from_db()
    assert grade_a.letter_grade == "A"
    assert grade_b.letter_grade == "C"
    assert unmatched.letter_grade is None


def test_backfill_letter_grades_dry_run_does_not_write():
    """--dry-run counts the grades it would update but does not change them"""
    grade = CourseRunGradeFactory.create(letter_grade=None, set_by_admin=False)
    stdout = StringIO()

    Command(stdout=stdout)._backfill_letter_grades(  # noqa: SLF001
        _letter_grade_conn([(grade, "A")]), {"dry_run": True}
    )

    assert "Would update 1 letter grades" in stdout.getvalue()
    grade.refresh_from_db()
    assert grade.letter_grade is None
    assert not CourseRunGradeAudit.objects.filter(course_run_grade=grade).exists()


@pytest.mark.usefixtures("starrocks_settings")
@pytest.mark.parametrize(
    ("options", "expected_clause", "expected_params"),
    [
        ({}, None, []),
        (
            {
                "courserun_readable_ids": "course-v1:MITx+A+1T2020, course-v1:MITx+B+1T2020"
            },
            " WHERE courserun_readable_id IN (%s, %s)",
            ["course-v1:MITx+A+1T2020", "course-v1:MITx+B+1T2020"],
        ),
        (
            {"courserun_readable_ids": "course-v1:MITx+A+1T2020' OR '1'='1"},
            " WHERE courserun_readable_id IN (%s)",
            ["course-v1:MITx+A+1T2020' OR '1'='1"],
        ),
    ],
)
def test_backfill_letter_grades_binds_courserun_filter(
    options, expected_clause, expected_params
):
    """--courserun-readable-ids values are bound as parameters, not put in the SQL"""
    conn = FakeConnection(columns=LETTER_GRADE_COLUMNS, rows=[])

    Command(stdout=StringIO())._backfill_letter_grades(  # noqa: SLF001
        conn, {**options, "limit": 5}
    )

    [(query, params)] = conn.executed
    assert query.endswith(f"{expected_clause or ''} LIMIT 5")
    assert "'" not in query
    assert params == expected_params


@pytest.mark.usefixtures("starrocks_settings")
def test_migrate_course_certificates_binds_courserun_filter():
    """The course_certificates migration uses the same bound filter"""
    conn = FakeConnection(columns=["user_mitxonline_id"], rows=[])

    Command(stdout=StringIO())._migrate_course_certificates(  # noqa: SLF001
        conn, {"courserun_readable_ids": "course-v1:MITx+A+1T2020"}
    )

    [(query, params)] = conn.executed
    assert query.endswith(" AND courserun_readable_id IN (%s)")
    assert params == ["course-v1:MITx+A+1T2020"]


@pytest.mark.usefixtures("starrocks_settings")
def test_migrate_enrollments_binds_courserun_filter():
    """The future_course_enrollments migration uses the same bound filter"""
    conn = FakeConnection(columns=["user_mitxonline_id"], rows=[])

    Command(stdout=StringIO())._migrate_enrollments(  # noqa: SLF001
        conn, {"courserun_readable_ids": "course-v1:MITx+A+1T2020", "limit": 5}
    )

    [(query, params)] = conn.executed
    assert query.endswith(" AND courserun_readable_id IN (%s) LIMIT 5")
    assert params == ["course-v1:MITx+A+1T2020"]


@pytest.mark.parametrize(
    ("helper", "model", "date_column", "id_column"),
    [
        (
            "_bulk_create_certificates",
            "CourseRunCertificate",
            "courseruncertificate_created_on",
            "courserun_id",
        ),
        (
            "_bulk_create_program_certificates",
            "ProgramCertificate",
            "program_certificate_issued_on",
            "program_id",
        ),
    ],
)
def test_bulk_create_certificates_reads_naive_issue_date_as_utc(
    mocker, helper, model, date_column, id_column
):
    """StarRocks sends certificate dates naive, in the session's UTC time zone"""
    bulk_create = mocker.patch.object(
        getattr(migrate_edx_data, model).objects, "bulk_create"
    )

    getattr(Command, helper)(
        [
            {
                "user_mitxonline_id": 1,
                id_column: 2,
                date_column: datetime(2024, 5, 6, 7, 8, 9),  # noqa: DTZ001
                # bulk_create is mocked, so the revision need not exist
                "certificate_page_revision_id": 3,
            }
        ],
        batch_size=10,
    )

    [certificate] = bulk_create.call_args.args[0]
    assert certificate.issue_date == datetime(2024, 5, 6, 7, 8, 9, tzinfo=UTC)


def test_warehouse_datetime_reads_iso_text():
    """The mitxonline_migration_* tables send timestamps as ISO 8601 text"""
    assert _warehouse_datetime("2024-05-06T07:08:09Z") == datetime(
        2024, 5, 6, 7, 8, 9, tzinfo=UTC
    )


def test_handle_rejects_edxorg_only_type_for_platform(mocker):
    """A type that only the edX.org tables support is an error, before connecting"""
    connect = mocker.patch.object(Command, "_connect_to_warehouse")

    with pytest.raises(CommandError, match="entitlements is not available"):
        call_command("migrate_edx_data", platform="xpro", type="entitlements")

    connect.assert_not_called()


@pytest.mark.parametrize(
    "migrate_type", ["future_course_enrollments", "future_enrollments"]
)
def test_handle_runs_future_course_enrollments_by_either_name(mocker, migrate_type):
    """future_enrollments is the old name of future_course_enrollments"""
    mocker.patch.object(Command, "_connect_to_warehouse")
    migrate = mocker.patch.object(Command, "_migrate_enrollments")

    call_command("migrate_edx_data", platform="xpro", type=migrate_type)

    migrate.assert_called_once()


@pytest.mark.usefixtures("starrocks_settings")
@pytest.mark.parametrize(
    ("method", "table", "expected_where"),
    [
        ("_migrate_course_runs", "mitxonline_migration_course_runs", " WHERE "),
        ("_migrate_users", "mitxonline_migration_users", " WHERE "),
        (
            "_migrate_course_certificates",
            "mitxonline_migration_course_enrollments",
            " AND ",
        ),
        (
            "_migrate_program_certificates",
            "mitxonline_migration_program_certificates",
            "AND ",
        ),
    ],
)
def test_platform_reads_its_rows_of_migration_tables(method, table, expected_where):
    """--platform xpro reads the mitxonline_migration_* table, filtered on source"""
    conn = FakeConnection(columns=[], rows=[])

    getattr(Command(stdout=StringIO()), method)(
        conn, {"platform": "xpro", "use_default_signatory": False}
    )

    [(query, _)] = conn.executed
    assert f"FROM ol_data_lake_production.{MIGRATION_SCHEMA}.{table} " in query
    assert f"{expected_where}source = 'xpro'" in query


def _full_discount(**kwargs):
    return UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_PERCENT_OFF, amount=100, **kwargs
    )


@pytest.mark.usefixtures("starrocks_settings")
def test_platform_enrollments_read_new_rows_of_the_platform():
    """XPRO future course enrollments read only the platform's new rows"""
    conn = FakeConnection(columns=[], rows=[])

    Command(stdout=StringIO())._migrate_enrollments(  # noqa: SLF001
        conn,
        {
            "platform": "xpro",
            "discount_code": _full_discount().discount_code,
            "courserun_readable_ids": "course-v1:xPRO+A+1T2020",
        },
    )

    [(query, params)] = conn.executed
    assert f"{MIGRATION_SCHEMA}.mitxonline_migration_course_enrollments " in query
    assert query.endswith(
        "AND source = 'xpro' AND migration_status = 'new' "
        "AND courserunenrollment_is_active = true "
        "AND courserun_readable_id IN (%s)"
    )
    assert params == ["course-v1:xPRO+A+1T2020"]


@pytest.mark.parametrize("discount_code", [None, "no-such-code"])
def test_platform_enrollments_need_an_existing_discount_code(discount_code):
    """Learners paid on xPRO, so the migration needs a discount code for the price"""
    conn = FakeConnection(columns=[], rows=[])

    with pytest.raises(CommandError, match="needs an existing --discount-code"):
        Command(stdout=StringIO())._migrate_enrollments(  # noqa: SLF001
            conn, {"platform": "xpro", "discount_code": discount_code}
        )

    assert conn.executed == []


@pytest.mark.parametrize(
    ("make_discount", "error"),
    [
        (OneTimeDiscountFactory.create, "redemption type is one-time"),
        (SetLimitDiscountFactory.create, "it has max redemptions"),
        (
            lambda: UnlimitedUseDiscountFactory.create(
                activation_date=now_in_utc() + timedelta(days=1)
            ),
            "it is not valid now",
        ),
    ],
)
def test_platform_enrollments_reject_limited_discount_codes(make_discount, error):
    """The order path does not check redemptions, so a limited code is refused"""
    conn = FakeConnection(columns=[], rows=[])
    discount = make_discount()

    with pytest.raises(CommandError, match=error):
        Command(stdout=StringIO())._migrate_enrollments(  # noqa: SLF001
            conn, {"platform": "xpro", "discount_code": discount.discount_code}
        )

    assert conn.executed == []


@pytest.fixture
def xpro_enrollment_rows(mocker):
    """Two users with a verified xPRO enrollment in a run with a product"""
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.subscribe_edx_course_emails")
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
    run = CourseRunFactory.create()
    with reversion.create_revision():
        ProductFactory.create(purchasable_object=run, price=Decimal(100))
    users = UserFactory.create_batch(2)
    return (
        run,
        users,
        FakeConnection(
            [
                "user_mitxonline_id",
                "courserun_id",
                "courserunenrollment_enrollment_mode",
            ],
            [(user.id, run.id, EDX_ENROLLMENT_VERIFIED_MODE) for user in users],
        ),
    )


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("amount", [100, 50])
def test_platform_enrollments_create_only_fully_discounted_orders(
    xpro_enrollment_rows, amount
):
    """Each xPRO row gets a fulfilled, fully discounted order with a verified enrollment, and a
    code that leaves a total above 0 creates neither and fails the command
    """
    run, users, conn = xpro_enrollment_rows
    discount = UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_PERCENT_OFF, amount=amount
    )

    stdout = StringIO()
    options = {"platform": "xpro", "discount_code": discount.discount_code}
    if amount < 100:
        with pytest.raises(CommandError, match="2 orders failed"):
            Command(stdout=stdout)._migrate_enrollments(conn, options)  # noqa: SLF001
    else:
        Command(stdout=stdout)._migrate_enrollments(conn, options)  # noqa: SLF001

    orders = Order.objects.filter(purchaser__in=users)
    enrollments = CourseRunEnrollment.objects.filter(run=run)
    if amount < 100:
        assert stdout.getvalue().count("the order total is 50.00, not 0") == 2
        assert "0 orders, 2 failed orders" in stdout.getvalue()
        assert not orders.exists()
        assert not enrollments.exists()
        return
    assert {(order.state, order.total_price_paid) for order in orders} == {
        (OrderStatus.FULFILLED, Decimal(0))
    }
    assert set(enrollments.values_list("user_id", "enrollment_mode")) == {
        (user.id, EDX_ENROLLMENT_VERIFIED_MODE) for user in users
    }


@pytest.mark.skip_nplusone_check
def test_platform_enrollments_use_only_the_discount_code(xpro_enrollment_rows):
    """A discount_id in a platform row does not replace --discount-code"""
    run, users, _ = xpro_enrollment_rows
    row_discount = _full_discount()
    conn = FakeConnection(
        [
            "user_mitxonline_id",
            "courserun_id",
            "courserunenrollment_enrollment_mode",
            "discount_id",
        ],
        [
            (user.id, run.id, EDX_ENROLLMENT_VERIFIED_MODE, row_discount.id)
            for user in users
        ],
    )
    code_discount = _full_discount()

    Command(stdout=StringIO())._migrate_enrollments(  # noqa: SLF001
        conn, {"platform": "xpro", "discount_code": code_discount.discount_code}
    )

    assert set(
        Order.objects.filter(purchaser__in=users).values_list(
            "discounts__redeemed_discount_id", flat=True
        )
    ) == {code_discount.id}


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("amount", [100, 50])
def test_platform_enrollments_upgrade_only_with_an_order(xpro_enrollment_rows, amount):
    """An audit enrollment becomes verified only when its order is fulfilled"""
    run, users, conn = xpro_enrollment_rows
    for user in users:
        CourseRunEnrollmentFactory.create(
            user=user, run=run, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
        )
    discount = UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_PERCENT_OFF, amount=amount
    )

    options = {"platform": "xpro", "discount_code": discount.discount_code}
    if amount < 100:
        with pytest.raises(CommandError, match="orders failed"):
            Command(stdout=StringIO())._migrate_enrollments(conn, options)  # noqa: SLF001
    else:
        Command(stdout=StringIO())._migrate_enrollments(conn, options)  # noqa: SLF001

    expected_mode = (
        EDX_ENROLLMENT_VERIFIED_MODE if amount == 100 else EDX_ENROLLMENT_AUDIT_MODE
    )
    assert set(
        CourseRunEnrollment.objects.filter(run=run).values_list(
            "user_id", "enrollment_mode"
        )
    ) == {(user.id, expected_mode) for user in users}


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("has_ended", [True, False])
def test_platform_enrollments_skip_runs_that_have_ended(
    xpro_enrollment_rows, has_ended
):
    """The platform tables also hold enrollments in ended runs, which get no order"""
    run, users, conn = xpro_enrollment_rows
    run.end_date = now_in_utc() - timedelta(hours=1) if has_ended else None
    run.save()

    stdout = StringIO()
    Command(stdout=stdout)._migrate_enrollments(  # noqa: SLF001
        conn, {"platform": "xpro", "discount_code": _full_discount().discount_code}
    )

    orders = Order.objects.filter(purchaser__in=users)
    assert orders.count() == (0 if has_ended else 2)
    assert CourseRunEnrollment.objects.filter(run=run).exists() is not has_ended
    assert ("Skipped 2 enrollments in runs that have ended" in stdout.getvalue()) is (
        has_ended
    )


@pytest.fixture
def xpro_program_rows(mocker):
    """Two users with an xPRO order for a program that has a product"""
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
    program = ProgramFactory.create()
    with reversion.create_revision():
        ProductFactory.create(purchasable_object=program, price=Decimal(100))
    users = UserFactory.create_batch(2)
    return (
        program,
        users,
        FakeConnection(
            ["user_mitxonline_id", "program_id"],
            [(user.id, program.id) for user in users],
        ),
    )


@pytest.mark.usefixtures("starrocks_settings")
def test_program_enrollments_read_ordered_rows_of_runs_not_ended():
    """Only rows with an order for a program run that has not ended are read"""
    conn = FakeConnection(columns=[], rows=[])

    Command(stdout=StringIO())._migrate_program_enrollments(  # noqa: SLF001
        conn,
        {
            "platform": "xpro",
            "discount_code": _full_discount().discount_code,
            "limit": 5,
        },
    )

    [(query, params)] = conn.executed
    assert f"{MIGRATION_SCHEMA}.mitxonline_migration_program_enrollments " in query
    assert "source = 'xpro'" in query
    assert query.endswith(
        "AND source_order_id IS NOT NULL AND programrun_end_on >= %s LIMIT 5"
    )
    assert params[0].startswith(now_in_utc().strftime("%Y-%m-%dT"))


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("is_audit", [True, False])
def test_program_enrollments_create_orders_once(
    mocker, django_capture_on_commit_callbacks, xpro_program_rows, is_audit
):
    """Each row gets one fulfilled, fully discounted order and an upgraded enrollment, with no
    receipt email, and a second run creates nothing
    """
    send_receipt = mocker.patch("ecommerce.models.Order.send_ecommerce_order_receipt")
    program, users, conn = xpro_program_rows
    if is_audit:
        for user in users:
            ProgramEnrollmentFactory.create(
                user=user, program=program, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
            )
    options = {"platform": "xpro", "discount_code": _full_discount().discount_code}

    stdout = StringIO()
    with django_capture_on_commit_callbacks(execute=True):
        for _ in range(2):
            Command(stdout=stdout)._migrate_program_enrollments(  # noqa: SLF001
                conn, options
            )

    orders = Order.objects.filter(purchaser__in=users)
    assert sorted(
        orders.values_list("purchaser_id", "state", "total_price_paid")
    ) == sorted((user.id, OrderStatus.FULFILLED, Decimal(0)) for user in users)
    assert set(
        ProgramEnrollment.objects.filter(program=program).values_list(
            "user_id", "enrollment_mode"
        )
    ) == {(user.id, PROGRAM_ENROLLMENT_UPGRADE_MODE) for user in users}
    assert "2 orders, 0 already ordered" in stdout.getvalue()
    assert "0 orders, 2 already ordered" in stdout.getvalue()
    send_receipt.assert_not_called()


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("failure", ["price", "enrollment"])
def test_program_enrollments_roll_back_failed_orders(
    mocker, xpro_program_rows, failure
):
    """An order that is not fully discounted, or whose enrollment fails, changes nothing and
    fails the command
    """
    program, users, conn = xpro_program_rows
    ProgramEnrollmentFactory.create(
        user=users[0], program=program, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )
    if failure == "enrollment":
        mocker.patch("courses.api.create_program_enrollments", return_value=[])
    discount = UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_PERCENT_OFF,
        amount=50 if failure == "price" else 100,
    )

    with pytest.raises(CommandError, match="2 orders failed"):
        Command(stdout=StringIO())._migrate_program_enrollments(  # noqa: SLF001
            conn, {"platform": "xpro", "discount_code": discount.discount_code}
        )

    assert not Order.objects.filter(purchaser__in=users).exists()
    assert list(
        ProgramEnrollment.objects.filter(program=program).values_list(
            "user_id", "enrollment_mode"
        )
    ) == [(users[0].id, EDX_ENROLLMENT_AUDIT_MODE)]


def test_program_enrollments_dry_run_creates_nothing(xpro_program_rows):
    """--dry-run only counts the orders"""
    _, users, conn = xpro_program_rows
    stdout = StringIO()

    Command(stdout=stdout)._migrate_program_enrollments(  # noqa: SLF001
        conn,
        {
            "platform": "xpro",
            "discount_code": _full_discount().discount_code,
            "dry_run": True,
        },
    )

    assert "[DRY RUN] Would create 2 orders" in stdout.getvalue()
    assert not Order.objects.filter(purchaser__in=users).exists()
    assert not ProgramEnrollment.objects.filter(user__in=users).exists()


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"platform": "edxorg"}, "not available for edxorg"),
        ({"platform": "xpro", "courserun_readable_ids": "a"}, "not available for prog"),
    ],
)
def test_handle_rejects_unsupported_program_enrollment_options(mocker, options, error):
    """Options the program migration can't apply are refused before it connects"""
    connect = mocker.patch.object(Command, "_connect_to_warehouse")

    with pytest.raises(CommandError, match=error):
        call_command("migrate_edx_data", type="future_program_enrollments", **options)

    connect.assert_not_called()


@pytest.mark.parametrize("has_matching_signatory", [True, False])
def test_platform_course_runs_match_signatories(has_matching_signatory):
    """An xPRO course needs no department or certificate count, but its signatory
    names must match a MITx Online signatory page, or the course is skipped
    """
    if not CourseIndexPage.objects.filter(live=True).exists():
        CourseIndexPageFactory.create()
    signatory = SignatoryPageFactory.create()
    signatory_name = signatory.name if has_matching_signatory else "No Such Signatory"
    conn = FakeConnection(
        columns=[
            "mitxonline_course_id",
            "course_readable_id",
            "course_title",
            "courserun_title",
            "courseware_id",
            "run_tag",
            "start_date",
            "end_date",
            "enrollment_start",
            "enrollment_end",
            "is_self_paced",
            "signatory_names",
        ],
        rows=[
            (
                None,
                "course-v1:xPRO+PCC",
                "Course",
                "Run",
                "course-v1:xPRO+PCC+R1",
                "R1",
                None,
                None,
                None,
                None,
                False,
                json.dumps([signatory_name]),
            )
        ],
    )

    Command(stdout=StringIO())._migrate_course_runs(  # noqa: SLF001
        conn, {"platform": "xpro", "use_default_signatory": False}
    )

    course = Course.objects.filter(readable_id="course-v1:xPRO+PCC").first()
    if not has_matching_signatory:
        assert course is None
        return
    assert not course.departments.exists()
    assert course.certificate_page.signatory_pages == [signatory]
    assert course.get_certificate_page_revision() is not None
    assert CourseRun.objects.filter(
        course=course, courseware_id="course-v1:xPRO+PCC+R1"
    ).exists()


PLATFORM_ENROLLMENT_COLUMNS = [
    "migration_status",
    "user_mitxonline_id",
    "courserun_id",
    "courserunenrollment_enrollment_mode",
    "courserunenrollment_is_active",
    "courserungrade_grade",
    "courserungrade_letter_grade",
    "courserungrade_is_passing",
    "courseruncertificate_is_revoked",
    "courseruncertificate_created_on",
    "certificate_page_revision_id",
]


def test_platform_course_certificates_apply_migration_status():
    """A new row is created, and each other row changes the record MITx Online has"""
    run = CourseRunFactory.create()
    revision_id = run.course.get_certificate_page_revision().id
    new_user = UserFactory.create()
    enrollment = CourseRunEnrollmentFactory.create(run=run, active=True)
    grade = CourseRunGradeFactory.create(
        course_run=run, grade=0.2, passed=False, set_by_admin=False
    )
    certificate = CourseRunCertificateFactory.create(course_run=run, is_revoked=False)

    def row(status, user, *, is_active=True, is_revoked=False):
        return (
            status,
            user.id,
            run.id,
            "verified",
            is_active,
            0.9,
            "A",
            True,
            is_revoked,
            "2024-05-06T07:08:09Z",
            revision_id,
        )

    conn = FakeConnection(
        columns=PLATFORM_ENROLLMENT_COLUMNS,
        rows=[
            row("new", new_user),
            row("status_changed", enrollment.user, is_active=False),
            row("grade_changed", grade.user),
            row("certificate_changed", certificate.user, is_revoked=True),
        ],
    )

    Command(stdout=StringIO())._migrate_course_certificates(  # noqa: SLF001
        conn, {"platform": "xpro"}
    )

    new_certificate = CourseRunCertificate.objects.get(user=new_user, course_run=run)
    assert new_certificate.issue_date == datetime(2024, 5, 6, 7, 8, 9, tzinfo=UTC)
    assert CourseRunEnrollment.objects.filter(user=new_user, run=run).exists()
    enrollment.refresh_from_db()
    assert enrollment.active is False
    grade.refresh_from_db()
    assert (grade.grade, grade.letter_grade, grade.passed) == (0.9, "A", True)
    assert CourseRunGradeAudit.objects.filter(course_run_grade=grade).exists()
    certificate.refresh_from_db()
    assert certificate.is_revoked is True


def test_platform_program_certificates_apply_certificate_changed():
    """A certificate_changed row sets the revoked status of the existing certificate"""
    certificate = ProgramCertificateFactory.create(is_revoked=False)
    conn = FakeConnection(
        columns=[
            "migration_status",
            "user_mitxonline_id",
            "program_id",
            "programcertificate_is_revoked",
            "program_certificate_issued_on",
            "certificate_page_revision_id",
        ],
        rows=[
            (
                "certificate_changed",
                certificate.user_id,
                certificate.program_id,
                True,
                "2024-05-06T07:08:09Z",
                certificate.certificate_page_revision_id,
            )
        ],
    )

    Command(stdout=StringIO())._migrate_program_certificates(  # noqa: SLF001
        conn, {"platform": "xpro"}
    )

    certificate.refresh_from_db()
    assert certificate.is_revoked is True


@pytest.mark.usefixtures("starrocks_settings")
@pytest.mark.parametrize(
    ("platform", "revision_filter"),
    [
        ("edxorg", "AND certificate_page_revision_id IS NOT NULL"),
        (
            "xpro",
            "AND (certificate_page_revision_id IS NOT NULL OR migration_status <> 'new') "
            "AND source = 'xpro'",
        ),
    ],
)
def test_program_certificates_need_revision_only_for_new_rows(
    platform, revision_filter
):
    """An xPRO revocation reaches the command without a page revision"""
    conn = FakeConnection(columns=[], rows=[])

    Command(stdout=StringIO())._migrate_program_certificates(  # noqa: SLF001
        conn, {"platform": platform}
    )

    [(query, _)] = conn.executed
    assert query.endswith(revision_filter)


@pytest.mark.parametrize(("letter_grade", "expected"), [("B", "B"), (None, "A")])
def test_grade_changed_keeps_letter_grade_without_one(letter_grade, expected):
    """A grade_changed row with no letter grade keeps the letter grade MITx Online has"""
    grade = CourseRunGradeFactory.create(
        grade=0.2, passed=False, letter_grade="A", set_by_admin=False
    )

    Command._update_course_run_records(  # noqa: SLF001
        [
            {
                "migration_status": "grade_changed",
                "user_mitxonline_id": grade.user_id,
                "courserun_id": grade.course_run_id,
                "courserungrade_grade": 0.9,
                "courserungrade_is_passing": True,
                "courserungrade_letter_grade": letter_grade,
            }
        ],
        dry_run=False,
    )

    grade.refresh_from_db()
    assert (grade.grade, grade.passed, grade.letter_grade) == (0.9, True, expected)


def test_course_certificates_dry_run_counts_rows_a_real_run_creates():
    """A dry run does not count a grade or certificate for a row a real run skips"""
    run = CourseRunFactory.create()
    revision_id = run.course.get_certificate_page_revision().id
    stdout = StringIO()
    conn = FakeConnection(
        columns=PLATFORM_ENROLLMENT_COLUMNS,
        rows=[
            (
                "new",
                UserFactory.create().id,
                run.id,
                "verified",
                True,
                grade,
                None,
                True,
                False,
                "2024-05-06T07:08:09Z",
                revision,
            )
            for grade, revision in [
                (0.9, revision_id),
                (None, revision_id),
                (0.9, None),
            ]
        ],
    )

    Command(stdout=stdout)._migrate_course_certificates(  # noqa: SLF001
        conn, {"platform": "xpro", "dry_run": True}
    )

    assert (
        "[DRY RUN] Would create 3 enrollments, 2 grades, 2 certificates"
        in stdout.getvalue()
    )


def test_program_certificates_dry_run_does_not_write():
    """A dry run counts the program enrollments, certificates and updates, and
    writes nothing
    """
    certificate = ProgramCertificateFactory.create(is_revoked=False)
    new_user = UserFactory.create()
    stdout = StringIO()
    conn = FakeConnection(
        columns=[
            "migration_status",
            "user_mitxonline_id",
            "program_id",
            "programcertificate_is_revoked",
            "program_certificate_issued_on",
            "certificate_page_revision_id",
        ],
        rows=[
            (
                status,
                user_id,
                certificate.program_id,
                is_revoked,
                "2024-05-06T07:08:09Z",
                certificate.certificate_page_revision_id,
            )
            for status, user_id, is_revoked in [
                ("new", new_user.id, False),
                ("certificate_changed", certificate.user_id, True),
            ]
        ],
    )

    Command(stdout=stdout)._migrate_program_certificates(  # noqa: SLF001
        conn, {"platform": "xpro", "dry_run": True}
    )

    assert not ProgramEnrollment.all_objects.filter(user=new_user).exists()
    assert not ProgramCertificate.all_objects.filter(user=new_user).exists()
    certificate.refresh_from_db()
    assert certificate.is_revoked is False
    assert "[DRY RUN] Would create 1 enrollments, 1 certificates" in stdout.getvalue()
    assert "[DRY RUN] Would update: 1 certificate_changed" in stdout.getvalue()


def test_course_runs_dry_run_does_not_write():
    """A dry run counts the courses and runs it would create, and writes nothing"""
    signatory = SignatoryPageFactory.create()
    stdout = StringIO()
    conn = FakeConnection(
        columns=[
            "mitxonline_course_id",
            "course_readable_id",
            "course_title",
            "courseware_id",
            "signatory_names",
        ],
        rows=[
            (
                None,
                "course-v1:xPRO+PCC",
                "Course",
                f"course-v1:xPRO+PCC+{run}",
                json.dumps([signatory.name]),
            )
            for run in ["R1", "R2"]
        ],
    )

    Command(stdout=stdout)._migrate_course_runs(  # noqa: SLF001
        conn, {"platform": "xpro", "use_default_signatory": False, "dry_run": True}
    )

    assert not Course.objects.filter(readable_id="course-v1:xPRO+PCC").exists()
    assert not CourseRun.objects.filter(
        courseware_id__startswith="course-v1:xPRO+PCC"
    ).exists()
    assert "[DRY RUN] Would create 1 courses, 2 course runs" in stdout.getvalue()
