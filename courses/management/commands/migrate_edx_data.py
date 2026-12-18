import json
import ssl
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

import pymysql
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from mitol.common.utils.datetime import now_in_utc
from reversion.models import Version

from cms.api import create_default_courseware_page
from cms.models import CertificatePage, SignatoryPage
from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.models import (
    Course,
    CourseRun,
    CourseRunCertificate,
    CourseRunEnrollment,
    CourseRunGrade,
    CourseRunGradeAudit,
    Department,
    Program,
    ProgramCertificate,
    ProgramEnrollment,
)
from ecommerce.api import fulfill_completed_order
from ecommerce.constants import (
    DISCOUNT_TYPE_FIXED_PRICE,
    PAYMENT_TYPE_LEGACY,
    REDEMPTION_TYPE_INTERNAL,
    ZERO_PAYMENT_DATA,
)
from ecommerce.models import (
    Discount,
    Order,
    OrderStatus,
    PendingOrder,
    Product,
    TaxRate,
)
from ecommerce.tax import calculate_tax
from openedx.api import repair_faulty_edx_user
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.models import GENDER_CHOICES, LegalAddress, User, UserProfile

# StarRocks fails a query whose result is still being read query_timeout seconds
# after it started (default 300), and the results below are streamed while each
# batch is written to the database, so a large type would outlive the default.
STARROCKS_QUERY_TIMEOUT_SECONDS = 24 * 60 * 60
STARROCKS_REQUIRED_SETTINGS = ("STARROCKS_HOST", "STARROCKS_USER")

MIGRATION_SCHEMA = "ol_warehouse_production_migration"
# The data platform builds these tables in the production lake only. StarRocks
# exposes it under this catalog.
STARROCKS_CATALOG = "ol_data_lake_production"

PLATFORM_EDXORG = "edxorg"
# The other platforms share the mitxonline_migration_* tables, one per value of the
# source column. Add a platform here when the data platform adds its source.
PLATFORMS = (PLATFORM_EDXORG, "xpro")
MIGRATION_TABLES = {
    "edxorg_to_mitxonline_course_runs": "mitxonline_migration_course_runs",
    "edxorg_to_mitxonline_users": "mitxonline_migration_users",
    "edxorg_to_mitxonline_enrollments": "mitxonline_migration_course_enrollments",
    "edxorg_to_mitxonline_program_certificates": (
        "mitxonline_migration_program_certificates"
    ),
}
PROGRAM_ENROLLMENTS_TABLE = "mitxonline_migration_program_enrollments"
MIGRATION_TABLE_TYPES = (
    "course_runs",
    "users",
    "course_certificates",
    "program_certificates",
    "future_course_enrollments",
    "future_program_enrollments",
)
# Old --type names, kept so existing commands still work
TYPE_ALIASES = {"future_enrollments": "future_course_enrollments"}


def _warehouse_table(table_name):
    return f"{STARROCKS_CATALOG}.{MIGRATION_SCHEMA}.{table_name}"


def _platform_table(edxorg_table_name, platform):
    """The platform's table, and the condition that selects its rows or None"""
    if platform == PLATFORM_EDXORG:
        return _warehouse_table(edxorg_table_name), None
    # platform comes from the --platform choices, so it is safe to inline
    return (
        _warehouse_table(MIGRATION_TABLES[edxorg_table_name]),
        f"source = '{platform}'",
    )


def _select_all_query(edxorg_table_name, options, condition=None):
    table, source_filter = _platform_table(
        edxorg_table_name, options.get("platform", PLATFORM_EDXORG)
    )
    query = f"SELECT * FROM {table}"  # noqa: S608
    if source_filter:
        query += f" WHERE {source_filter}"
    if condition:
        query += f" AND {condition}"
    if options.get("limit") is not None:
        query += f" LIMIT {int(options['limit'])}"
    return query


def _split_new_rows(rows):
    """
    Split rows into the ones to create and the ones that change a record MITx Online
    already has. Only the mitxonline_migration_* tables have migration_status, so
    every edX.org row is one to create.
    """
    new_rows = []
    update_rows = []
    for row in rows:
        if row.get("migration_status", "new") == "new":
            new_rows.append(row)
        else:
            update_rows.append(row)
    return new_rows, update_rows


def _warehouse_placeholders(count):
    """Query placeholders in pymysql's paramstyle"""
    return ", ".join(["%s"] * count)


def _warehouse_list(value):
    """Read an array column, which StarRocks sends as JSON text."""
    if value is None:
        return []
    return json.loads(value)


def _warehouse_datetime(value):
    """Read a timestamp column. StarRocks sends it naive, in the session's time zone,
    which _connect_to_starrocks sets to UTC. The mitxonline_migration_* tables send
    it as ISO 8601 text.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _connect_to_starrocks():
    return pymysql.connect(
        host=settings.STARROCKS_HOST,
        port=settings.STARROCKS_PORT,
        user=settings.STARROCKS_USER,
        password=settings.STARROCKS_PASSWORD,
        # Verifies the chain against the system CAs and the hostname.
        # pymysql skips the hostname check when ssl_ca is unset, even
        # with ssl_verify_identity=True, so a context is passed instead.
        ssl=ssl.create_default_context(),
        # Stream rows as fetchmany asks for them; the default cursor reads
        # the whole result into memory at execute.
        cursorclass=pymysql.cursors.SSCursor,
        # StarRocks renders a timestamp with time zone in the session's
        # time zone, and sends it without one.
        init_command=(
            "SET time_zone = '+00:00', "
            f"query_timeout = {STARROCKS_QUERY_TIMEOUT_SECONDS}"
        ),
    )


class Command(BaseCommand):
    help = (
        "Migrate the edX data via the data platform's StarRocks warehouse to the "
        "corresponding models in MITx Online "
        "e.g Course, CourseRun, CoursePage CertificatePage, etc."
    )

    def _connect_to_warehouse(self):
        missing = [
            name for name in STARROCKS_REQUIRED_SETTINGS if not getattr(settings, name)
        ]
        if missing:
            msg = f"{', '.join(missing)} must be set to read the edX migration tables from StarRocks"
            raise CommandError(msg)
        try:
            conn = _connect_to_starrocks()
            self.stdout.write(self.style.SUCCESS("Successfully connected to StarRocks"))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Failed to connect to StarRocks: {e}"))
            raise
        else:
            return conn

    def _create_course(self, row):
        """
        Create a new Course instance or get an existing one using data from the row.

        Args:
            row (dict): Dictionary containing course data from the warehouse

        Returns:
            tuple: Tuple containing (Course instance, boolean indicating if created)
            - Course instance: The created or retrieved Course model instance
            - boolean: True if a new course was created, False if existing was retrieved
        """
        course, created = Course.objects.get_or_create(
            readable_id=row.get("course_readable_id"),
            defaults={
                "title": row.get("course_title"),
                "readable_id": row.get("course_readable_id"),
                "live": False,
            },
        )
        # Only the edX.org table has departments
        if row.get("department_name"):
            department, _ = Department.objects.get_or_create(
                name=row["department_name"]
            )
            course.departments.add(department)
        course.save()

        return course, created

    def _create_course_certificate_page(self, course_page, course_title, signatories):
        """
        Create a certificate page for a course and associate it with a signatory.

        Args:
            course_page: The course page to create the certificate page under
            course_title: Title of the course to use in certificate
            signatories: The SignatoryPage instances to associate with the certificate

        Returns:
            The created CertificatePage instance

        """
        certificate_page = course_page.add_child(
            instance=CertificatePage(
                product_name=course_title,
                title=f"Certificate For {course_title}",
                live=True,
            )
        )

        if signatories:
            # Create the signatory block with only required fields
            signatory_blocks = [
                {"type": "signatory", "value": signatory.id}
                for signatory in signatories
            ]
            certificate_page.signatories = signatory_blocks

        # Save the page first to create the initial content
        certificate_page.save()

        # Create a new revision
        revision = certificate_page.save_revision()
        revision.publish()

        return certificate_page

    def _create_course_run(self, course, row):
        """
        Create a new CourseRun instance for the given course using data from row.

        Args:
            course (Course): Course model instance to create the run for
            row (dict): Dictionary containing course run data from the warehouse

        Returns:
            tuple: Tuple containing (CourseRun instance, boolean indicating if created)
        """
        course_run, created_run = CourseRun.objects.get_or_create(
            courseware_id=row.get("courseware_id"),
            defaults={
                "course": course,
                "run_tag": row.get("run_tag"),
                "start_date": _warehouse_datetime(row.get("start_date")),
                "end_date": _warehouse_datetime(row.get("end_date")),
                "enrollment_start": _warehouse_datetime(row.get("enrollment_start")),
                "enrollment_end": _warehouse_datetime(row.get("enrollment_end")),
                "title": row.get("courserun_title"),
                "live": True,
                "is_self_paced": row.get("is_self_paced"),
            },
        )
        return course_run, created_run

    def _get_signatories(self, signatory_list, use_default_signatory):
        """
        Get SignatoryPage based on the provided list of names or use the default signatory.

        Args:
            signatory_list (str | None): The signatory_names array column, as StarRocks sends it
            use_default_signatory: Boolean indicating whether to use the default signatory

        Returns:
            list: List of SignatoryPage
        """
        if use_default_signatory:
            signatory_obj = SignatoryPage.objects.first()
            if not signatory_obj:
                self.stdout.write(
                    self.style.ERROR(
                        "No signatory found in the system. Please create at least one SignatoryPage instance."
                    )
                )
                exit(-1)  # noqa: PLR1722
            return [signatory_obj]

        signatory_names = [
            name.strip()
            for name in _warehouse_list(signatory_list)
            if isinstance(name, str) and name.strip()
        ]
        return list(SignatoryPage.objects.filter(name__in=signatory_names))

    def _migrate_course_runs(self, conn, options):
        """
        Migrate course runs,their associated courses, course pages, and course certificate pages
        """
        use_default_signatory = options["use_default_signatory"]
        batch_size = options.get("batch_size", 1000)
        dry_run = bool(options.get("dry_run"))
        is_edxorg = options.get("platform", PLATFORM_EDXORG) == PLATFORM_EDXORG
        # dry run only: courses already counted, across rows of the same course
        dry_run_courses = set()

        cur = conn.cursor()

        cur.execute(_select_all_query("edxorg_to_mitxonline_course_runs", options))
        columns = [desc[0] for desc in cur.description]

        course_success_count = 0
        run_success_count = 0

        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            for result in results:
                row = dict(zip(columns, result))
                # The other platforms' table has neither column and holds only the
                # runs to create
                if is_edxorg and self._lacks_department_or_certificates(row):
                    continue

                signatories = self._get_signatories(
                    row.get("signatory_names"), use_default_signatory
                )

                # A certificate page needs at least one signatory
                if not signatories and row.get("mitxonline_course_id") is None:
                    self.stdout.write(
                        self.style.ERROR(
                            f"No valid signatories found with names {row.get('signatory_names')} for course "
                            f"{row.get('course_readable_id')}, skipping it."
                        )
                    )
                    continue

                if dry_run:
                    course_new, run_new = self._dry_run_course_run(row, dry_run_courses)
                    course_success_count += course_new
                    run_success_count += run_new
                    continue

                course, pages_created = self._create_course_with_pages(row, signatories)
                course_success_count += pages_created

                _, run_created = self._create_course_run(course, row)
                if run_created:
                    run_success_count += 1

        prefix = "[DRY RUN] Would create" if dry_run else "Created"
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix} {course_success_count} courses, "
                f"{run_success_count} course runs"
            )
        )

    def _create_course_with_pages(self, row, signatories):
        """
        Get or create the row's course. A new course also gets its course page and
        certificate page.

        Returns:
            tuple: (Course, whether a new course and its pages were created)
        """
        course, course_created = self._create_course(row)
        if not course_created:
            return course, False
        try:
            course_page = create_default_courseware_page(course, live=False)
            self._create_course_certificate_page(
                course_page, row.get("course_title"), signatories
            )
        except Exception as e:  # noqa: BLE001
            self.stdout.write(
                self.style.ERROR(
                    f"Could not create CMS page {course.readable_id}, skipping it: {e}"
                )
            )
            return course, False
        return course, True

    @staticmethod
    def _lacks_department_or_certificates(row):
        """An edX.org course that is not in MITx Online needs a department, and
        any course needs at least one certificate
        """
        return (
            not row.get("department_name") and row.get("mitxonline_course_id") is None
        ) or (
            row.get("certificate_count") is None
            or int(row.get("certificate_count", 0)) < 1
        )

    @staticmethod
    def _dry_run_course_run(row, counted_courses):
        """
        Whether a real run would create the row's course and course run.

        Returns:
            tuple: (course would be created, course run would be created)
        """
        readable_id = row.get("course_readable_id")
        course_new = (
            readable_id not in counted_courses
            and not Course.objects.filter(readable_id=readable_id).exists()
        )
        counted_courses.add(readable_id)
        run_new = not CourseRun.objects.filter(
            courseware_id=row.get("courseware_id")
        ).exists()
        return course_new, run_new

    @staticmethod
    def _bulk_create_users(rows, existing_emails, batch_size):
        """
        Create users in bulk, skipping those with existing emails.
        """
        new_users = []
        new_emails = []
        for row in rows:
            email = row.get("user_email")
            if not email or email in existing_emails:
                continue
            user = User(
                username=email,
                email=email,
                name=row.get("user_full_name"),
                is_staff=False,
                is_active=True,
                is_superuser=False,
            )
            user.set_unusable_password()
            new_users.append(user)
            new_emails.append(email)

        User.objects.bulk_create(
            new_users, batch_size=batch_size, ignore_conflicts=True
        )

        if not new_emails:
            return []

        # bulk_create never populates .pk on the returned objects when
        # ignore_conflicts=True is used - on any database backend, per
        # Django's own documented behavior, since it can't reliably map a
        # generated id back to a specific input object once some rows may
        # have been silently skipped on conflict. Re-fetch by email (unique
        # per users_user_email_unique) to get real ids for
        # _bulk_create_legal_addresses/_bulk_create_user_profiles to key off
        # of - without this, those two methods filter on ids that are all
        # None, match zero rows, and silently never create anything.
        return list(User.objects.filter(email__in=new_emails))

    @staticmethod
    def _bulk_create_legal_addresses(created_users, row_lookup_by_id, batch_size):
        """
        Create legal addresses in bulk for the given users.

        Only creates records for users that do not already have a LegalAddress.
        Uses a blank country when none is provided in the row data.
        """
        legal_addresses = []
        user_ids = [user.id for user in created_users]
        saved_users = User.objects.filter(id__in=user_ids)

        existing_user_ids = set(
            LegalAddress.objects.filter(user_id__in=user_ids).values_list(
                "user_id", flat=True
            )
        )

        for user in saved_users:
            if user.id in existing_user_ids:
                continue
            user_data = row_lookup_by_id.get(user.id)
            if not user_data:
                continue
            country = user_data.get("user_address_country") or ""
            legal_addresses.append(
                LegalAddress(
                    user=user,
                    country=country,
                    state=user_data.get("user_address_state") or None,
                    postal_code=user_data.get("user_address_postal_code") or "",
                    street_address_1=user_data.get("user_address_street_1") or "",
                    street_address_2=user_data.get("user_address_street_2") or "",
                    city=user_data.get("user_address_city") or "",
                )
            )
        if legal_addresses:
            LegalAddress.objects.bulk_create(
                legal_addresses, batch_size=batch_size, ignore_conflicts=True
            )

    @staticmethod
    def _bulk_create_user_profiles(
        created_users, row_lookup_by_id, batch_size, gender_map
    ):
        """
        Create user profiles in bulk for the given users.

        Only creates records for users that do not already have a UserProfile.
        Uses blank gender and year_of_birth when none is provided in the row data.
        """
        user_profiles = []
        user_ids = [user.id for user in created_users]
        saved_users = User.objects.filter(id__in=user_ids)

        existing_user_ids = set(
            UserProfile.objects.filter(user_id__in=user_ids).values_list(
                "user_id", flat=True
            )
        )

        for user in saved_users:
            if user.id in existing_user_ids:
                continue
            user_data = row_lookup_by_id.get(user.id)
            if not user_data:
                continue
            gender = user_data.get("user_gender")
            birth_year = user_data.get("user_birth_year")
            user_profiles.append(
                UserProfile(
                    user=user, year_of_birth=birth_year, gender=gender_map.get(gender)
                )
            )
        if user_profiles:
            UserProfile.objects.bulk_create(
                user_profiles, batch_size=batch_size, ignore_conflicts=True
            )

    def _migrate_users(self, conn, options):
        """
        Migrate users from edX to MITx Online. Create User, LegalAddress, and UserProfile instances.
        """
        batch_size = options.get("batch_size", 1000)
        dry_run = options.get("dry_run")

        cur = conn.cursor()

        condition, params = self._courserun_filter(options)
        if condition:
            if options.get("platform", PLATFORM_EDXORG) == PLATFORM_EDXORG:
                msg = "--courserun-readable-ids is not available for edxorg users"
                raise CommandError(msg)
            # IN, not a join: a user enrolled in two of the runs would come back twice
            table, source_filter = _platform_table(
                "edxorg_to_mitxonline_enrollments", options["platform"]
            )
            condition = (
                f"source_user_id IN (SELECT source_user_id FROM {table} "  # noqa: S608
                f"WHERE {source_filter} AND {condition})"
            )
        cur.execute(
            _select_all_query("edxorg_to_mitxonline_users", options, condition), params
        )
        columns = [desc[0] for desc in cur.description]

        # e.g. {"Male": "m", "Female": "f"}
        GENDER_MAP = {label: code for code, label in GENDER_CHOICES}

        user_creation_count = 0
        # dry-run only: lowercased emails already counted, across batches
        dry_run_counted = set()
        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            rows = [dict(zip(columns, r)) for r in results]

            row_lookup = {
                row["user_email"]: row for row in rows if row.get("user_email")
            }
            emails = list(row_lookup.keys())

            # usernames too: migrated users get username=email, so an email
            # matching an existing username would conflict on create
            existing_emails = {
                value
                for pair in User.objects.filter(
                    Q(username__in=emails) | Q(email__in=emails)
                ).values_list("username", "email")
                for value in pair
            }

            if dry_run:
                # email uniqueness is case-insensitive (user_email_unique), so
                # count the way a real run's inserts would succeed or conflict
                existing_lower = set(
                    User.objects.annotate(email_lower=Lower("email"))
                    .filter(email_lower__in=[email.lower() for email in emails])
                    .values_list("email_lower", flat=True)
                )
                for email in emails:
                    key = email.lower()
                    if (
                        email not in existing_emails
                        and key not in existing_lower
                        and key not in dry_run_counted
                    ):
                        dry_run_counted.add(key)
                        user_creation_count += 1
                continue

            created_users = self._bulk_create_users(rows, existing_emails, batch_size)
            user_creation_count += len(created_users)

            id_row_lookup = {
                user.id: row_lookup[user.email]
                for user in created_users
                if user.email in row_lookup
            }
            self._bulk_create_legal_addresses(created_users, id_row_lookup, batch_size)
            self._bulk_create_user_profiles(
                created_users, id_row_lookup, batch_size, GENDER_MAP
            )

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] Would create {user_creation_count} users"
                )
            )
            return

        self.stdout.write(self.style.SUCCESS(f"{user_creation_count} users created"))

    def _repair_migrated_user_profiles(self, conn, options):
        """
        Backfill LegalAddress/UserProfile rows for users left without them by
        a historical bug in _bulk_create_users: bulk_create(ignore_conflicts=True)
        never populates .pk on the objects passed into it, so every call here
        used to build id_row_lookup keyed on user.id=None and then filter
        User.objects.filter(id__in=[None, ...]), which always matches zero
        rows - LegalAddress/UserProfile silently never got created for any
        user who went through this command, regardless of the row data
        the warehouse actually had for them.

        This re-scans the same edX table used by _migrate_users, but only
        acts on users already missing one of these rows - real, already-saved
        User objects with real ids, so the existing bulk-create helpers work
        correctly here the same way they already do for the enrollments
        migration's opportunistic repair path.
        """
        limit = options.get("limit")
        batch_size = options.get("batch_size", 1000)
        dry_run = options.get("dry_run")

        affected_users = list(
            User.objects.filter(
                Q(legal_address__isnull=True) | Q(user_profile__isnull=True)
            ).only("id", "email")
        )
        if limit is not None:
            affected_users = affected_users[:limit]
        affected_by_email = {user.email: user for user in affected_users if user.email}

        self.stdout.write(
            f"{len(affected_by_email)} users found missing "
            f"LegalAddress and/or UserProfile"
        )

        cur = conn.cursor()
        cur.execute(f"SELECT * FROM {_warehouse_table('edxorg_to_mitxonline_users')}")  # noqa: S608
        columns = [desc[0] for desc in cur.description]

        # e.g. {"Male": "m", "Female": "f"}
        GENDER_MAP = {label: code for code, label in GENDER_CHOICES}

        repaired_emails = set()
        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            rows = [dict(zip(columns, r)) for r in results]

            matched_users = []
            row_lookup_by_id = {}
            for row in rows:
                email = row.get("user_email")
                user = affected_by_email.get(email)
                if user is None or email in repaired_emails:
                    continue
                matched_users.append(user)
                row_lookup_by_id[user.id] = row
                repaired_emails.add(email)

            if not matched_users:
                continue

            if dry_run:
                continue

            self._bulk_create_legal_addresses(
                matched_users, row_lookup_by_id, batch_size
            )
            self._bulk_create_user_profiles(
                matched_users, row_lookup_by_id, batch_size, GENDER_MAP
            )

        unmatched = len(affected_by_email) - len(repaired_emails)
        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] Would repair {len(repaired_emails)} users"
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Repaired {len(repaired_emails)} users")
            )
        if unmatched:
            self.stdout.write(
                self.style.WARNING(
                    f"{unmatched} affected users had no matching row in "
                    f"edxorg_to_mitxonline_users - still missing "
                    f"LegalAddress/UserProfile, needs manual review"
                )
            )

    @staticmethod
    def _bulk_create_enrollments(
        rows,
        batch_size,
        edx_enrolled=True,  # noqa: FBT002
    ):
        new_enrollment_objects = [
            CourseRunEnrollment(
                user_id=row["user_mitxonline_id"],
                run_id=row["courserun_id"],
                enrollment_mode=row["courserunenrollment_enrollment_mode"],
                edx_enrolled=edx_enrolled,
                edx_emails_subscription=False,
                active=True,
            )
            for row in rows
        ]
        if not new_enrollment_objects:
            return 0

        CourseRunEnrollment.objects.bulk_create(
            new_enrollment_objects,
            batch_size=batch_size,
            ignore_conflicts=True,
        )
        return len(new_enrollment_objects)

    @staticmethod
    def _bulk_create_grades(rows, batch_size):
        new_grade_objects = [
            CourseRunGrade(
                user_id=row["user_mitxonline_id"],
                course_run_id=row["courserun_id"],
                grade=row["courserungrade_grade"],
                passed=row["courserungrade_is_passing"],
                letter_grade=row.get("courserungrade_letter_grade"),
            )
            for row in rows
            # A certificate row can have no grade; CourseRunGrade.grade is not
            # nullable, and one such row would fail the whole bulk insert
            if row["courserungrade_grade"] is not None
        ]

        if not new_grade_objects:
            return 0

        CourseRunGrade.objects.bulk_create(
            new_grade_objects, batch_size=batch_size, ignore_conflicts=True
        )
        return len(new_grade_objects)

    @staticmethod
    def _bulk_create_certificates(rows, batch_size):
        new_certificate_objects = [
            CourseRunCertificate(
                user_id=row["user_mitxonline_id"],
                course_run_id=row["courserun_id"],
                issue_date=_warehouse_datetime(row["courseruncertificate_created_on"]),
                certificate_page_revision_id=row["certificate_page_revision_id"],
            )
            for row in rows
            # The revision is null when no revision of the course's certificate page
            # has the certificate's signatories, and one such row would fail the whole
            # bulk insert
            if row["certificate_page_revision_id"] is not None
        ]
        if not new_certificate_objects:
            return 0

        CourseRunCertificate.objects.bulk_create(
            new_certificate_objects, batch_size=batch_size, ignore_conflicts=True
        )
        return len(new_certificate_objects)

    @staticmethod
    def _courserun_filter(options):
        readable_ids = [
            readable_id.strip()
            for readable_id in (options.get("courserun_readable_ids") or "").split(",")
            if readable_id.strip()
        ]
        if not readable_ids:
            return None, []
        placeholders = _warehouse_placeholders(len(readable_ids))
        return f"courserun_readable_id IN ({placeholders})", readable_ids

    def _migrate_course_certificates(self, conn, options):
        """
        Migrate certificates from edX to MITx Online. Create CourseRunEnrollment, CourseRunGrade,
        and CourseRunCertificate instances.
        """
        limit = options.get("limit")
        batch_size = options.get("batch_size", 1000)
        dry_run = options.get("dry_run")
        cur = conn.cursor()

        table, source_filter = _platform_table(
            "edxorg_to_mitxonline_enrollments", options.get("platform", PLATFORM_EDXORG)
        )
        certificate_filter = "courseruncertificate_created_on IS NOT NULL"
        if source_filter:
            # A row that changes an existing enrollment can have no certificate
            certificate_filter = f"({certificate_filter} OR migration_status <> 'new') AND {source_filter}"
        query = (
            f"SELECT * FROM {table} "  # noqa: S608
            "WHERE user_mitxonline_id IS NOT NULL AND courserun_id IS NOT NULL "
            f"AND {certificate_filter}"
        )
        courserun_filter, params = self._courserun_filter(options)
        if courserun_filter:
            query += f" AND {courserun_filter}"

        if limit is not None:
            query += f" LIMIT {int(limit)}"

        cur.execute(query, params)
        columns = [desc[0] for desc in cur.description]

        total_enrollments = 0
        total_grades = 0
        total_certificates = 0
        total_skipped_certificates = 0
        total_updates = Counter()
        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            rows, update_rows = _split_new_rows(dict(zip(columns, r)) for r in results)
            total_updates += self._update_course_run_records(
                update_rows, dry_run=dry_run
            )
            # _bulk_create_certificates skips these rows
            total_skipped_certificates += sum(
                1 for row in rows if row["certificate_page_revision_id"] is None
            )

            if dry_run:
                # The same rows _bulk_create_grades and _bulk_create_certificates keep
                total_enrollments += len(rows)
                total_grades += sum(
                    1 for row in rows if row["courserungrade_grade"] is not None
                )
                total_certificates += sum(
                    1 for row in rows if row["certificate_page_revision_id"] is not None
                )

                self.stdout.write(
                    self.style.WARNING(
                        f"[DRY RUN] Would create "
                        f"{total_enrollments} enrollments, "
                        f"{total_grades} grades, "
                        f"{total_certificates} certificates"
                    )
                )
            else:
                # Bulk create enrollments, grades, and certificates
                total_enrollments += self._bulk_create_enrollments(rows, batch_size)
                total_grades += self._bulk_create_grades(rows, batch_size)
                total_certificates += self._bulk_create_certificates(rows, batch_size)

                self.stdout.write(
                    self.style.SUCCESS(
                        f"{total_enrollments} enrollments created, "
                        f"{total_grades} grades created, "
                        f"{total_certificates} certificates created"
                    )
                )

        self._write_updates(total_updates, dry_run=dry_run)
        if total_skipped_certificates:
            self.stdout.write(
                self.style.WARNING(
                    f"Skipped {total_skipped_certificates} certificates with no "
                    "certificate_page_revision_id: no revision of the course's "
                    "certificate page has the certificate's signatories"
                )
            )

    def _write_updates(self, counts, *, dry_run):
        if not counts:
            return
        summary = ", ".join(f"{count} {status}" for status, count in counts.items())
        if dry_run:
            self.stdout.write(self.style.WARNING(f"[DRY RUN] Would update: {summary}"))
        else:
            self.stdout.write(self.style.SUCCESS(f"Updated: {summary}"))

    @staticmethod
    def _update_course_run_records(rows, *, dry_run):
        """
        Apply the rows that change an enrollment, grade or certificate that MITx
        Online already has, as their migration_status says.

        Returns:
            Counter: The number of rows for each migration_status
        """
        counts = Counter(row["migration_status"] for row in rows)
        if dry_run:
            return counts

        now = now_in_utc()
        for row in rows:
            user_id = row["user_mitxonline_id"]
            run_id = row["courserun_id"]
            status = row["migration_status"]
            if status == "status_changed":
                CourseRunEnrollment.all_objects.filter(
                    user_id=user_id, run_id=run_id
                ).update(
                    active=bool(row["courserunenrollment_is_active"]), updated_on=now
                )
            elif status == "grade_changed":
                if row["courserungrade_grade"] is None:
                    continue
                # Hold the lock from the set_by_admin check through the save, so an
                # admin override made in between is not overwritten
                with transaction.atomic():
                    grade = CourseRunGrade.objects.select_for_update().filter(
                        user_id=user_id, course_run_id=run_id
                    ).first() or CourseRunGrade(user_id=user_id, course_run_id=run_id)
                    if grade.set_by_admin:
                        continue
                    grade.grade = row["courserungrade_grade"]
                    grade.passed = bool(row["courserungrade_is_passing"])
                    # Keep a letter grade that --type letter_grades backfilled
                    if row.get("courserungrade_letter_grade") is not None:
                        grade.letter_grade = row["courserungrade_letter_grade"]
                    grade.save_and_log(None)
            elif status == "certificate_changed":
                is_revoked = bool(row["courseruncertificate_is_revoked"])
                updated = CourseRunCertificate.all_objects.filter(
                    user_id=user_id, course_run_id=run_id
                ).update(is_revoked=is_revoked, updated_on=now)
                # dbt also marks a valid certificate that MITx Online lacks as changed
                if not updated and not is_revoked:
                    Command._bulk_create_certificates([row], batch_size=1)
        return counts

    @staticmethod
    def _update_letter_grades(rows, *, dry_run):
        """
        Set letter_grade on the CourseRunGrade rows that match the given rows. Grades
        that already have a letter grade are not changed.

        Returns:
            int: The number of grades updated, or that would be updated on a dry run
        """
        letter_by_key = {
            (row["user_mitxonline_id"], row["courserun_id"]): row[
                "courserungrade_letter_grade"
            ]
            for row in rows
            if row["courserungrade_letter_grade"]
        }
        if not letter_by_key:
            return 0

        user_ids = {user_id for user_id, _ in letter_by_key}
        run_ids = {run_id for _, run_id in letter_by_key}
        with transaction.atomic():
            candidates = (
                CourseRunGrade.objects.select_for_update()
                .filter(user_id__in=user_ids, course_run_id__in=run_ids)
                .filter(Q(letter_grade__isnull=True) | Q(letter_grade=""))
            )
            grades = [
                grade
                for grade in candidates
                if (grade.user_id, grade.course_run_id) in letter_by_key
            ]
            if dry_run or not grades:
                return len(grades)

            # bulk_update skips save_and_log, so the audit rows are written here
            now = now_in_utc()
            audits = []
            for grade in grades:
                data_before = grade.to_dict()
                grade.letter_grade = letter_by_key[(grade.user_id, grade.course_run_id)]
                grade.updated_on = now
                audits.append(
                    CourseRunGradeAudit(
                        course_run_grade=grade,
                        acting_user=None,
                        call_stack="migrate_edx_data --type letter_grades",
                        data_before=data_before,
                        data_after=grade.to_dict(),
                    )
                )
            CourseRunGrade.objects.bulk_update(grades, ["letter_grade", "updated_on"])
            CourseRunGradeAudit.objects.bulk_create(audits)
        return len(grades)

    def _backfill_letter_grades(self, conn, options):
        """
        Backfill letter grades from edX.org for CourseRunGrade rows that have none,
        such as the grades that the course_certificates migration created.
        """
        limit = options.get("limit")
        batch_size = options.get("batch_size", 1000)
        dry_run = options.get("dry_run")
        cur = conn.cursor()

        query = (
            "SELECT user_mitxonline_id, courserun_id, courserungrade_letter_grade "  # noqa: S608
            f"FROM {_warehouse_table('edxorg_to_mitxonline_letter_grades')}"
        )
        courserun_filter, params = self._courserun_filter(options)
        if courserun_filter:
            query += f" WHERE {courserun_filter}"

        if limit is not None:
            query += f" LIMIT {int(limit)}"

        cur.execute(query, params)
        columns = [desc[0] for desc in cur.description]

        total_rows = 0
        total_updated = 0
        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            rows = [dict(zip(columns, r)) for r in results]
            total_rows += len(rows)
            total_updated += self._update_letter_grades(rows, dry_run=dry_run)

        prefix = "[DRY RUN] Would update" if dry_run else "Updated"
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix} {total_updated} letter grades "
                f"from {total_rows} edX.org letter grade rows"
            )
        )

    @staticmethod
    def _bulk_create_program_enrollments(rows, batch_size, *, dry_run=False):
        user_ids = {row["user_mitxonline_id"] for row in rows}
        program_ids = {row["program_id"] for row in rows}
        existing = set(
            ProgramEnrollment.all_objects.filter(
                user_id__in=user_ids,
                program_id__in=program_ids,
            ).values_list("user_id", "program_id")
        )
        # These come with an earned program certificate, not a purchase, so the
        # enrollment is audit: the certificate doesn't depend on the mode, and an
        # upgraded enrollment would entitle the learner to verified runs for free.
        new_enrollment_objects = [
            ProgramEnrollment(
                user_id=row["user_mitxonline_id"],
                program_id=row["program_id"],
                enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            )
            for row in rows
            if (row["user_mitxonline_id"], row["program_id"]) not in existing
        ]
        if dry_run or not new_enrollment_objects:
            return len(new_enrollment_objects)

        ProgramEnrollment.all_objects.bulk_create(
            new_enrollment_objects,
            batch_size=batch_size,
            ignore_conflicts=True,
        )
        return len(new_enrollment_objects)

    @staticmethod
    def _bulk_create_program_certificates(rows, batch_size, *, dry_run=False):
        user_ids = {row["user_mitxonline_id"] for row in rows}
        program_ids = {row["program_id"] for row in rows}
        existing = set(
            ProgramCertificate.all_objects.filter(
                user_id__in=user_ids,
                program_id__in=program_ids,
            ).values_list("user_id", "program_id")
        )
        new_certificate_objects = [
            ProgramCertificate(
                user_id=row["user_mitxonline_id"],
                program_id=row["program_id"],
                issue_date=_warehouse_datetime(row["program_certificate_issued_on"]),
                certificate_page_revision_id=row["certificate_page_revision_id"],
            )
            for row in rows
            if (row["user_mitxonline_id"], row["program_id"]) not in existing
        ]
        if dry_run or not new_certificate_objects:
            return len(new_certificate_objects)

        ProgramCertificate.objects.bulk_create(
            new_certificate_objects,
            batch_size=batch_size,
            ignore_conflicts=True,
        )
        return len(new_certificate_objects)

    def _migrate_program_certificates(self, conn, options):
        """
        Migrate program certificates from edX to MITx Online. Create ProgramEnrollment
        and ProgramCertificate instances.
        """
        limit = options.get("limit")
        batch_size = options.get("batch_size", 1000)
        dry_run = bool(options.get("dry_run"))

        cur = conn.cursor()

        table, source_filter = _platform_table(
            "edxorg_to_mitxonline_program_certificates",
            options.get("platform", PLATFORM_EDXORG),
        )
        revision_filter = "certificate_page_revision_id IS NOT NULL"
        if source_filter:
            # Only a new certificate needs a revision; a revocation updates an
            # existing one, which is already pinned to its revision
            revision_filter = (
                f"({revision_filter} OR migration_status <> 'new') AND {source_filter}"
            )
        query = (
            f"SELECT * FROM {table} "  # noqa: S608
            "WHERE user_mitxonline_id IS NOT NULL AND program_id IS NOT NULL "
            f"AND {revision_filter}"
        )

        if limit is not None:
            query += f" LIMIT {int(limit)}"

        cur.execute(query)
        columns = [desc[0] for desc in cur.description]

        total_enrollments = 0
        total_certificates = 0
        total_updates = Counter()

        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            rows, update_rows = _split_new_rows(dict(zip(columns, r)) for r in results)
            # The only change a program certificate row can carry is
            # certificate_changed: the revoked status differs from MITx Online
            now = now_in_utc()
            for row in [] if dry_run else update_rows:
                ProgramCertificate.all_objects.filter(
                    user_id=row["user_mitxonline_id"], program_id=row["program_id"]
                ).update(
                    is_revoked=bool(row["programcertificate_is_revoked"]),
                    updated_on=now,
                )
            total_updates += Counter(row["migration_status"] for row in update_rows)

            total_enrollments += self._bulk_create_program_enrollments(
                rows, batch_size, dry_run=dry_run
            )
            total_certificates += self._bulk_create_program_certificates(
                rows, batch_size, dry_run=dry_run
            )

        prefix = (
            "[DRY RUN] Would create"
            if dry_run
            else "Program certificate migration complete:"
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix} {total_enrollments} enrollments, "
                f"{total_certificates} certificates"
            )
        )
        self._write_updates(total_updates, dry_run=dry_run)

    def _migrate_entitlements(self, conn, options):  # noqa: PLR0915
        """
        Migrate entitlement from edX to MITx Online. Create program Order instances.
        """
        limit = options.get("limit")
        batch_size = options.get("batch_size", 1000)

        cur = conn.cursor()

        product_content_type_id = ContentType.objects.get_for_model(Product).id

        query = (
            f"SELECT * FROM {_warehouse_table('edxorg_to_mitxonline_program_entitlements')} "  # noqa: S608
            "WHERE order_id IS NULL"
        )

        if limit is not None:
            query += f" LIMIT {int(limit)}"

        cur.execute(query)
        columns = [desc[0] for desc in cur.description]

        created_orders = 0

        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            batch = [dict(zip(columns, r)) for r in results]

            # Bulk-fetch all objects needed by this batch
            program_ids = {row["program_id"] for row in batch}
            user_ids = {row["user_mitxonline_id"] for row in batch}
            product_version_ids = {row["product_version_id"] for row in batch}

            programs = {p.id: p for p in Program.objects.filter(id__in=program_ids)}
            users = {u.id: u for u in User.objects.filter(id__in=user_ids)}
            product_versions = {
                v.id: v for v in Version.objects.filter(id__in=product_version_ids)
            }

            for row in batch:
                try:
                    program = programs.get(row["program_id"])
                    user = users.get(row["user_mitxonline_id"])
                    product_version = product_versions.get(row["product_version_id"])
                    product = (
                        Product.all_objects.filter(
                            id=product_version.field_dict.get("id")
                        ).first()
                        if product_version
                        else None
                    )

                    if not all([program, user, product_version, product]):
                        missing = [
                            name
                            for name, val in [
                                ("program", program),
                                ("user", user),
                                ("product_version", product_version),
                                ("product", product),
                            ]
                            if not val
                        ]
                        self.stdout.write(
                            self.style.ERROR(
                                f"Missing objects {missing} for row: {row}"
                            )
                        )
                        continue

                    if (
                        product_version.content_type_id != product_content_type_id
                        or product_version.field_dict.get("id") != product.id
                    ):
                        self.stdout.write(
                            self.style.ERROR(
                                f"product_version={product_version.id} does not match "
                                f"product={product.id} for row: {row}"
                            )
                        )
                        continue

                    existing_enrollment = ProgramEnrollment.all_objects.filter(
                        user=user,
                        program=program,
                    ).first()
                    if (
                        existing_enrollment
                        and existing_enrollment.enrollment_mode
                        == PROGRAM_ENROLLMENT_UPGRADE_MODE
                    ):
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping order creation: user={user.id} is already enrolled "
                                f"in upgraded mode for program={program.id}"
                            )
                        )
                        continue

                    with transaction.atomic():
                        order = PendingOrder.create_from_product(
                            product, user, discount=None
                        )
                        # create_from_product always pins the Line to the product's
                        # most recent reversion Version. Re-pin it to the historical
                        # version recorded at the time the entitlement was granted,
                        # so the order reflects the price that was actually paid.
                        line = order.lines.get(
                            purchased_object_id=product.object_id,
                            purchased_content_type_id=product.content_type_id,
                        )
                        if line.product_version_id != product_version.id:
                            line.product_version = product_version
                            line.save(update_fields=["product_version"])
                            # product_version just moved, so the recorded price
                            # is stale.
                            line.record_discounted_unit_price()
                            order.total_price_paid = line.discounted_price
                            order.save(update_fields=["total_price_paid", "updated_on"])
                        fulfill_completed_order(
                            order,
                            payment_data=ZERO_PAYMENT_DATA,
                            already_enrolled=True,
                        )
                        created_orders += 1

                except Exception as e:  # noqa: BLE001
                    self.stdout.write(
                        self.style.ERROR(
                            f"Failed to migrate entitlement row: {row} error: {e}"
                        )
                    )

        self.stdout.write(self.style.SUCCESS(f"Created {created_orders} Orders"))

    @staticmethod
    def _upgrade_enrollment_modes(verified_rows, existing_enrollments):
        """
        Upgrade enrollment mode to verified for any existing enrollments whose
        current mode differs. Scoped only to verified rows to avoid downgrading
        enrollments not covered by this migration.
        """
        upgrade_q = Q()
        for row in verified_rows:
            existing_mode = existing_enrollments.get(
                (row["user_mitxonline_id"], row["courserun_id"])
            )
            if (
                existing_mode is not None
                and existing_mode != EDX_ENROLLMENT_VERIFIED_MODE
            ):
                upgrade_q |= Q(
                    user_id=row["user_mitxonline_id"],
                    run_id=row["courserun_id"],
                )
        if upgrade_q:
            CourseRunEnrollment.all_objects.filter(upgrade_q).update(
                enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
            )

    def _repair_user(self, user, repaired_user_ids):
        """Attempt to repair a faulty edX user, skipping if already repaired."""
        if user.id in repaired_user_ids:
            return
        try:
            created_user, created_auth_token = repair_faulty_edx_user(user)
            repaired_user_ids.add(user.id)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Repaired user {user.id}: created_user={created_user}, created_auth_token={created_auth_token}"
                )
            )
        except Exception as e:  # noqa: BLE001
            self.stdout.write(
                self.style.WARNING(
                    f"repair_faulty_edx_user failed for user {user.id}, continuing: {e}"
                )
            )

    @staticmethod
    def _paid_amount_discount(platform, amount):
        code = f"{platform}-paid-{amount}"
        # Internal, so no learner can redeem the code
        discount, _ = Discount.objects.get_or_create(
            discount_code=code,
            defaults={
                "amount": amount,
                "discount_type": DISCOUNT_TYPE_FIXED_PRICE,
                "redemption_type": REDEMPTION_TYPE_INTERNAL,
                "payment_type": PAYMENT_TYPE_LEGACY,
            },
        )
        if (
            discount.discount_type != DISCOUNT_TYPE_FIXED_PRICE
            or discount.amount != amount
        ):
            msg = f"discount code {code} exists and is not a fixed price of {amount}"
            raise ValueError(msg)
        return discount

    @staticmethod
    def _migration_taxes(row, amount):
        if not row.get("order_tax_amount"):
            return [], Decimal("0.00")
        tax_rate = TaxRate.objects.filter(
            country_code=row["order_tax_country_code"],
            tax_rate=row["order_tax_rate"],
        ).first()
        if not tax_rate:
            msg = (
                f"there is no active {row['order_tax_country_code']} "
                f"tax rate of {row['order_tax_rate']}%"
            )
            raise ValueError(msg)
        return (
            [calculate_tax(amount, tax_rate)],
            Decimal(row["order_tax_amount"]).quantize(Decimal("0.01")),
        )

    def _create_paid_order(self, user, product, row, platform):
        if row.get("order_total_price_paid") is None:
            msg = f"the row has no {platform} order"
            raise ValueError(msg)
        amount = Decimal(row["order_total_price_paid"]).quantize(Decimal("0.01"))
        taxes, tax_amount = self._migration_taxes(row, amount)
        discount = (
            None
            if amount == product.price
            else self._paid_amount_discount(platform, amount)
        )
        # create_from_product can't tax an order, so use the path checkout uses
        order = PendingOrder._create_with_data(  # noqa: SLF001
            PendingOrder,
            [(product, None)],
            user,
            [discount],
            taxes_by_product={product.id: taxes},
        )
        # A fixed price above the product price does not apply
        if order.total_price_paid != amount + tax_amount:
            msg = (
                f"the order total is {order.total_price_paid}, "
                f"not the {amount + tax_amount} paid on {platform}"
            )
            raise ValueError(msg)
        return order

    def _migrate_enrollments(self, conn, options):  # noqa: C901, PLR0915
        """
        Migrate the future course run enrollments to MITx Online. Create Orders for the verified enrollments.
        """
        limit = options.get("limit")
        batch_size = options.get("batch_size", 1000)
        dry_run = options.get("dry_run")

        cur = conn.cursor()

        table, source_filter = _platform_table(
            "edxorg_to_mitxonline_enrollments",
            options.get("platform", PLATFORM_EDXORG),
        )
        query = (
            f"SELECT * FROM {table} "  # noqa: S608
            "WHERE user_mitxonline_id IS NOT NULL AND courserun_id IS NOT NULL "
            "AND courseruncertificate_created_on IS NULL"
        )
        if source_filter:
            query += (
                f" AND {source_filter} AND migration_status = 'new'"
                " AND courserunenrollment_is_active = true"
            )
        courserun_filter, params = self._courserun_filter(options)
        if courserun_filter:
            query += f" AND {courserun_filter}"
        if limit is not None:
            query += f" LIMIT {int(limit)}"

        cur.execute(query, params)
        columns = [desc[0] for desc in cur.description]

        total_enrollments = 0
        total_orders = 0
        total_ended = 0
        total_failed = 0
        repaired_user_ids = set()

        GENDER_MAP = {label: code for code, label in GENDER_CHOICES}

        while True:
            results = cur.fetchmany(batch_size)
            if not results:
                break

            rows = [dict(zip(columns, r)) for r in results]
            if source_filter:
                # Unlike the edxorg table, the platform tables also hold
                # enrollments in runs that have ended
                ended_run_ids = set(
                    CourseRun.objects.filter(
                        id__in={row["courserun_id"] for row in rows},
                        end_date__lt=now_in_utc(),
                    ).values_list("id", flat=True)
                )
                total_ended += sum(row["courserun_id"] in ended_run_ids for row in rows)
                rows = [row for row in rows if row["courserun_id"] not in ended_run_ids]

            verified_rows = [
                row
                for row in rows
                if row.get("courserunenrollment_enrollment_mode")
                == EDX_ENROLLMENT_VERIFIED_MODE
            ]

            if dry_run:
                total_enrollments += len(rows)
                total_orders += len(verified_rows)
                self.stdout.write(
                    self.style.WARNING(
                        f"[DRY RUN] Would create "
                        f"{total_enrollments} enrollments, "
                        f"{total_orders} verified orders"
                    )
                )
                continue

            all_user_ids = {
                row["user_mitxonline_id"]
                for row in rows
                if row.get("user_mitxonline_id")
            }
            verified_user_ids = {row["user_mitxonline_id"] for row in verified_rows}
            existing_enrollments = {
                (uid, rid): mode
                for uid, rid, mode in CourseRunEnrollment.all_objects.filter(
                    user_id__in=verified_user_ids,
                    run_id__in={row["courserun_id"] for row in verified_rows},
                ).values_list("user_id", "run_id", "enrollment_mode")
            }

            # Only bulk-create non-verified enrollments here. Verified enrollments
            # are created atomically inside each order's transaction.atomic() block via
            # fulfill_completed_order → create_run_enrollments. Creating them here
            # (before the order loop) leads to inconsistent state if the script is
            # interrupted: the enrollment exists in the DB but no order is ever created.
            non_verified_rows = [
                row
                for row in rows
                if row.get("courserunenrollment_enrollment_mode")
                != EDX_ENROLLMENT_VERIFIED_MODE
            ]
            total_enrollments += self._bulk_create_enrollments(
                non_verified_rows,
                batch_size,
                edx_enrolled=False,
            )

            product_version_ids = {
                row["product_version_id"]
                for row in verified_rows
                if row.get("product_version_id")
            }
            discount_ids = {
                row["discount_id"] for row in verified_rows if row.get("discount_id")
            }

            all_users = {u.id: u for u in User.objects.filter(id__in=all_user_ids)}
            product_versions = {
                v.id: v for v in Version.objects.filter(id__in=product_version_ids)
            }
            discounts = {d.id: d for d in Discount.objects.filter(id__in=discount_ids)}

            verified_courserun_ids = {row["courserun_id"] for row in verified_rows}
            courserun_ct_id = ContentType.objects.get(
                app_label="courses", model="courserun"
            ).pk
            existing_fulfilled_order_pairs = set(
                Order.objects.filter(
                    state=OrderStatus.FULFILLED,
                    purchaser_id__in=verified_user_ids,
                    lines__purchased_content_type_id=courserun_ct_id,
                    lines__purchased_object_id__in=verified_courserun_ids,
                ).values_list("purchaser_id", "lines__purchased_object_id")
            )
            # Fulfillment upgrades the enrollment of each new order. Upgrade here
            # only rows that already have an order, so a failed order leaves the
            # enrollment as it was.
            self._upgrade_enrollment_modes(
                [
                    row
                    for row in verified_rows
                    if (row["user_mitxonline_id"], row["courserun_id"])
                    in existing_fulfilled_order_pairs
                ],
                existing_enrollments,
            )

            id_row_lookup = {
                row["user_mitxonline_id"]: row
                for row in rows
                if row.get("user_mitxonline_id")
            }
            unsynced_users = [
                user
                for user in all_users.values()
                # The platform tables have no sync or profile columns to repair from
                if not source_filter
                and not id_row_lookup.get(user.id, {}).get(
                    "openedxuser_has_been_synced"
                )
            ]
            self._bulk_create_legal_addresses(unsynced_users, id_row_lookup, batch_size)
            self._bulk_create_user_profiles(
                unsynced_users, id_row_lookup, batch_size, GENDER_MAP
            )
            for user in unsynced_users:
                self._repair_user(user, repaired_user_ids)

            for row in verified_rows:
                try:
                    if (
                        row["user_mitxonline_id"],
                        row["courserun_id"],
                    ) in existing_fulfilled_order_pairs:
                        continue

                    user = all_users.get(row["user_mitxonline_id"])
                    product_version = product_versions.get(
                        row.get("product_version_id")
                    )
                    product = (
                        Product.all_objects.filter(
                            id=product_version.field_dict.get("id")
                        ).first()
                        if product_version
                        else source_filter
                        and Product.objects.filter(
                            content_type_id=courserun_ct_id,
                            object_id=row["courserun_id"],
                        ).first()
                    )
                    if not all([user, product]):
                        missing = [
                            name
                            for name, val in [("user", user), ("product", product)]
                            if not val
                        ]
                        self.stdout.write(
                            self.style.ERROR(
                                f"Missing objects {missing} for row: {row}"
                            )
                        )
                        continue

                    with transaction.atomic():
                        order = (
                            self._create_paid_order(
                                user, product, row, options["platform"]
                            )
                            if source_filter
                            else PendingOrder.create_from_product(
                                product,
                                user,
                                discount=discounts.get(row.get("discount_id")),
                            )
                        )
                        fulfill_completed_order(
                            order,
                            payment_data=ZERO_PAYMENT_DATA,
                            already_enrolled=True,
                        )
                        total_orders += 1

                except Exception as e:  # noqa: BLE001
                    total_failed += 1
                    self.stdout.write(
                        self.style.ERROR(
                            f"Failed to create order for enrollment row: {row} error: {e}"
                        )
                    )

        if total_ended:
            self.stdout.write(
                self.style.WARNING(
                    f"Skipped {total_ended} enrollments in runs that have ended"
                )
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Enrollment migration complete: "
                f"{total_enrollments} enrollments, {total_orders} orders, "
                f"{total_failed} failed orders"
            )
        )
        # The edxorg migration only logs a failed order
        if source_filter and total_failed:
            msg = f"{total_failed} orders failed"
            raise CommandError(msg)

    def _migrate_program_enrollments(self, conn, options):
        """
        Create an order for each learner who paid on the source platform for a program
        run that has not ended. Fulfilling the order creates or upgrades the enrollment.
        """
        batch_size = options.get("batch_size", 1000)
        dry_run = bool(options.get("dry_run"))

        # An upgraded enrollment gives access to the program's verified runs, so a
        # program run that has ended, or has no end date, gets no order. The dates are ISO 8601 strings.
        query = (
            "SELECT user_mitxonline_id, program_id, order_total_price_paid, "  # noqa: S608
            "order_tax_amount, order_tax_rate, order_tax_country_code "
            f"FROM {_warehouse_table(PROGRAM_ENROLLMENTS_TABLE)} "
            f"WHERE source = '{options['platform']}' "
            "AND user_mitxonline_id IS NOT NULL AND program_id IS NOT NULL "
            "AND source_order_id IS NOT NULL AND programrun_end_on >= %s"
        )
        if options.get("limit") is not None:
            query += f" LIMIT {int(options['limit'])}"

        cur = conn.cursor()
        cur.execute(query, [now_in_utc().strftime("%Y-%m-%dT%H:%M:%S")])
        program_content_type = ContentType.objects.get_for_model(Program)
        totals = Counter()

        columns = [desc[0] for desc in cur.description]
        while batch := cur.fetchmany(batch_size):
            results = [dict(zip(columns, result)) for result in batch]
            user_ids = {row["user_mitxonline_id"] for row in results}
            program_ids = {row["program_id"] for row in results}
            users = User.objects.in_bulk(user_ids)
            products = {
                product.object_id: product
                for product in Product.objects.filter(
                    content_type=program_content_type, object_id__in=program_ids
                )
            }
            ordered = set(
                Order.objects.filter(
                    state=OrderStatus.FULFILLED,
                    purchaser_id__in=user_ids,
                    lines__purchased_content_type=program_content_type,
                    lines__purchased_object_id__in=program_ids,
                ).values_list("purchaser_id", "lines__purchased_object_id")
            )

            for row in results:
                user_id, program_id = row["user_mitxonline_id"], row["program_id"]
                if (user_id, program_id) in ordered:
                    totals["skipped"] += 1
                    continue
                try:
                    self._create_program_order(
                        users.get(user_id),
                        products.get(program_id),
                        row,
                        options["platform"],
                        dry_run=dry_run,
                    )
                except Exception as e:  # noqa: BLE001
                    totals["failed"] += 1
                    self.stdout.write(
                        self.style.ERROR(
                            f"Failed to create order for user={user_id} "
                            f"program={program_id} error: {e}"
                        )
                    )
                else:
                    ordered.add((user_id, program_id))
                    totals["created"] += 1

        prefix = (
            "[DRY RUN] Would create"
            if dry_run
            else "Program enrollment migration complete:"
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix} {totals['created']} orders, "
                f"{totals['skipped']} already ordered, {totals['failed']} failed orders"
            )
        )
        if totals["failed"]:
            msg = f"{totals['failed']} orders failed"
            raise CommandError(msg)

    def _create_program_order(self, user, product, row, platform, *, dry_run=False):
        if not user or not product:
            msg = f"missing {'user' if not user else 'active product'}"
            raise ValueError(msg)
        if dry_run:
            return
        with transaction.atomic():
            order = self._create_paid_order(user, product, row, platform)
            # already_enrolled only stops the receipt email
            fulfill_completed_order(
                order, payment_data=ZERO_PAYMENT_DATA, already_enrolled=True
            )
            # Fulfillment logs an enrollment error instead of raising it
            if not ProgramEnrollment.objects.filter(
                user=user,
                program_id=product.object_id,
                enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
            ).exists():
                msg = "the program enrollment was not created"
                raise ValueError(msg)

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--use-default-signatory",
            action="store_true",
            help="Use default signatory for certificate pages for testing purposes, which is the first signatory.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Limit the number of rows processed from the warehouse (for testing purposes)",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="Number of warehouse rows to process per batch (default: 1000). The whole result is read into memory first.",
        )
        parser.add_argument(
            "--type",
            choices=[
                "course_runs",
                "users",
                "course_certificates",
                "program_certificates",
                "entitlements",
                "future_course_enrollments",
                "future_enrollments",
                "future_program_enrollments",
                "repair_migrated_profiles",
                "letter_grades",
            ],
            default="course_runs",
            help="Choose which migration to run: course_runs, users, course_certificates, program_certificates, entitlements, future_course_enrollments (old name: future_enrollments), future_program_enrollments (not for edxorg), repair_migrated_profiles, letter_grades (default: course_runs)",
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--courserun-readable-ids",
            type=str,
            help="Comma-separated list of course run readable IDs to migrate",
        )
        parser.add_argument(
            "--platform",
            choices=PLATFORMS,
            default=PLATFORM_EDXORG,
            help=(
                "The platform to migrate from (default: edxorg). edxorg reads the "
                "edxorg_to_mitxonline_* tables. The other platforms read their rows "
                "of the mitxonline_migration_* tables and support only "
                f"{', '.join(MIGRATION_TABLE_TYPES)}."
            ),
        )

    @staticmethod
    def _check_type_options(migrate_type, platform, options):
        if platform != PLATFORM_EDXORG and migrate_type not in MIGRATION_TABLE_TYPES:
            msg = (
                f"--type {migrate_type} is not available for --platform {platform}. "
                f"Choose one of: {', '.join(MIGRATION_TABLE_TYPES)}"
            )
            raise CommandError(msg)
        if migrate_type == "future_program_enrollments":
            if platform == PLATFORM_EDXORG:
                msg = "--type future_program_enrollments is not available for edxorg"
                raise CommandError(msg)
            if options.get("courserun_readable_ids"):
                msg = "--courserun-readable-ids is not available for programs"
                raise CommandError(msg)

    def handle(self, *args, **options):  # pylint: disable=unused-argument # noqa: ARG002
        migrate_type = options.get("type")
        migrate_type = TYPE_ALIASES.get(migrate_type, migrate_type)
        self._check_type_options(
            migrate_type, options.get("platform", PLATFORM_EDXORG), options
        )

        conn = self._connect_to_warehouse()

        if migrate_type == "course_runs":
            self.stdout.write("Migrating the edX course runs ...")
            self._migrate_course_runs(conn, options)

        if migrate_type == "users":
            self.stdout.write("Migrating the edX users ...")
            self._migrate_users(conn, options)

        if migrate_type == "repair_migrated_profiles":
            self.stdout.write(
                "Repairing LegalAddress/UserProfile rows missed by a "
                "historical bug in the users migration ..."
            )
            self._repair_migrated_user_profiles(conn, options)

        if migrate_type == "course_certificates":
            self.stdout.write(
                "Migrating the edX course enrollments, grades and certificates ..."
            )
            self._migrate_course_certificates(conn, options)

        if migrate_type == "program_certificates":
            self.stdout.write(
                "Migrating the edX program enrollments and certificates ..."
            )
            self._migrate_program_certificates(conn, options)

        if migrate_type == "entitlements":
            self.stdout.write(
                "Migrating the edX entitlements to program orders and enrollments ..."
            )
            self._migrate_entitlements(conn, options)

        if migrate_type == "future_course_enrollments":
            self.stdout.write("Migrating the edX future course enrollments ...")
            self._migrate_enrollments(conn, options)

        if migrate_type == "future_program_enrollments":
            self.stdout.write("Migrating the future program enrollments ...")
            self._migrate_program_enrollments(conn, options)

        if migrate_type == "letter_grades":
            self.stdout.write("Backfilling edX.org letter grades ...")
            self._backfill_letter_grades(conn, options)
