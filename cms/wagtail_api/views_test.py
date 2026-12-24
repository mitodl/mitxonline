"""Tests for Wagtail API views."""

from datetime import date

import pytest
import wagtail_factories
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time
from rest_framework.test import APIClient
from rest_framework_api_key.models import APIKey

from cms.factories import CoursePageFactory, ProgramPageFactory
from cms.models import ProductPageFAQ, ProductPageTestimonial

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("fully_configured_wagtail"),
]


@pytest.fixture
def anon_client():
    """Anonymous API client with no authentication."""
    return APIClient()


# --- Permission tests (get_permissions) ---


def test_anonymous_can_access_course_pages(anon_client):
    """Anonymous users can list course pages."""
    CoursePageFactory.create(include_in_learn_catalog=True)
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.coursepage"}
    )
    assert resp.status_code == 200


def test_anonymous_can_access_program_pages(anon_client):
    """Anonymous users can list program pages."""
    ProgramPageFactory.create(include_in_learn_catalog=True)
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.programpage"}
    )
    assert resp.status_code == 200


def test_anonymous_can_access_certificate_pages(anon_client):
    """Anonymous users can list certificate pages."""
    CoursePageFactory.create()
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.certificatepage"}
    )
    assert resp.status_code == 200


def test_anonymous_denied_without_type(anon_client):
    """Anonymous users are denied when no type filter is provided."""
    resp = anon_client.get(reverse("wagtailapi:pages:listing"))
    assert resp.status_code == 403


def test_anonymous_denied_for_non_public_page_types(anon_client):
    """Anonymous users are denied for page types that are not publicly accessible."""
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.resourcepage"}
    )
    assert resp.status_code == 403


def test_authenticated_can_list_pages_without_type(user_drf_client):
    """Authenticated users can list pages without specifying a type."""
    resp = user_drf_client.get(reverse("wagtailapi:pages:listing"))
    assert resp.status_code == 200


# --- Queryset filtering tests (get_queryset) ---


def test_anonymous_course_pages_filtered_by_include_in_learn_catalog(anon_client):
    """Anonymous users only see course pages with include_in_learn_catalog=True."""
    visible = CoursePageFactory.create(include_in_learn_catalog=True)
    hidden = CoursePageFactory.create(include_in_learn_catalog=False)
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.coursepage"}
    )
    assert resp.status_code == 200
    page_ids = [item["id"] for item in resp.json()["items"]]
    assert visible.id in page_ids
    assert hidden.id not in page_ids


def test_anonymous_program_pages_filtered_by_b2b_only(anon_client):
    """Anonymous users do not see program pages linked to b2b_only programs."""
    visible = ProgramPageFactory.create(include_in_learn_catalog=True)
    b2b_page = ProgramPageFactory.create(
        include_in_learn_catalog=True, program__b2b_only=True
    )
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.programpage"}
    )
    assert resp.status_code == 200
    page_ids = [item["id"] for item in resp.json()["items"]]
    assert visible.id in page_ids
    assert b2b_page.id not in page_ids


def test_anonymous_program_pages_filtered_by_include_in_learn_catalog(anon_client):
    """Anonymous users only see program pages with include_in_learn_catalog=True."""
    visible = ProgramPageFactory.create(include_in_learn_catalog=True)
    excluded = ProgramPageFactory.create(include_in_learn_catalog=False)
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.programpage"}
    )
    assert resp.status_code == 200
    page_ids = [item["id"] for item in resp.json()["items"]]
    assert visible.id in page_ids
    assert excluded.id not in page_ids


@pytest.mark.skip_nplusone_check
def test_authenticated_sees_all_course_pages_regardless_of_catalog_flag(
    user_drf_client,
):
    """Authenticated users see all course pages, including those not in the learn catalog."""
    in_catalog = CoursePageFactory.create(include_in_learn_catalog=True)
    not_in_catalog = CoursePageFactory.create(include_in_learn_catalog=False)
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.coursepage"}
    )
    assert resp.status_code == 200
    page_ids = [item["id"] for item in resp.json()["items"]]
    assert in_catalog.id in page_ids
    assert not_in_catalog.id in page_ids


def test_authenticated_sees_b2b_program_pages(user_drf_client):
    """Authenticated users see program pages for b2b_only programs."""
    b2b_page = ProgramPageFactory.create(program__b2b_only=True)
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.programpage"}
    )
    assert resp.status_code == 200
    page_ids = [item["id"] for item in resp.json()["items"]]
    assert b2b_page.id in page_ids


# --- ReadableIDFilter tests ---


def test_readable_id_filter_returns_matching_course_page(user_drf_client):
    """Filtering by readable_id returns only the page with the matching course readable_id."""
    target = CoursePageFactory.create()
    other = CoursePageFactory.create()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:listing"),
        {"type": "cms.coursepage", "readable_id": target.course.readable_id},
    )
    assert resp.status_code == 200
    page_ids = [item["id"] for item in resp.json()["items"]]
    assert target.id in page_ids
    assert other.id not in page_ids


def test_readable_id_filter_replaces_spaces_with_plus(user_drf_client):
    """Spaces in the readable_id query param are treated as + signs (URL encoding)."""
    target = CoursePageFactory.create()
    # Course readable_ids follow the format "course-v1:PyT+Course{n}", so replacing
    # + with a space simulates a URL-decoded parameter that the filter should normalize.
    readable_id_with_space = target.course.readable_id.replace("+", " ")
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:listing"),
        {"type": "cms.coursepage", "readable_id": readable_id_with_space},
    )
    assert resp.status_code == 200
    page_ids = [item["id"] for item in resp.json()["items"]]
    assert target.id in page_ids


# --- detail_view tests ---


def test_detail_view_returns_correct_page(user_drf_client):
    """The detail endpoint returns the correct page by primary key."""
    page = CoursePageFactory.create()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["id"] == page.id


def test_detail_view_certificate_page_with_valid_revision(user_drf_client):
    """Requesting a certificate page with a valid revision_id returns that revision."""
    course_page = CoursePageFactory.create()
    cert_page = course_page.certificate_page
    revision = cert_page.save_revision()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": cert_page.id}),
        {"revision_id": revision.id},
    )
    assert resp.status_code == 200


def test_detail_view_certificate_page_with_invalid_revision_returns_404(
    user_drf_client,
):
    """Requesting a certificate page with a nonexistent revision_id returns 404."""
    course_page = CoursePageFactory.create()
    cert_page = course_page.certificate_page
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": cert_page.id}),
        {"revision_id": 999999},
    )
    assert resp.status_code == 404


def test_detail_view_non_certificate_page_ignores_revision_id(user_drf_client):
    """Passing revision_id when requesting a non-certificate page has no effect."""
    page = CoursePageFactory.create()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id}),
        {"revision_id": 999999},
    )
    assert resp.status_code == 200
    assert resp.json()["id"] == page.id


# --- Meta field tests ---


def test_listing_response_includes_live_in_meta(user_drf_client):
    """Course page listing responses include 'live' in each item's meta."""
    CoursePageFactory.create()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:listing"), {"type": "cms.coursepage"}
    )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) > 0
    assert "live" in items[0]["meta"]
    assert "last_published_at" in items[0]["meta"]


# --- show_course_outline field tests ---


def test_course_page_detail_exposes_show_course_outline_default(user_drf_client):
    """CoursePage detail returns show_course_outline, on by default."""
    page = CoursePageFactory.create()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["show_course_outline"] is True


def test_course_page_detail_exposes_show_course_outline_when_off(user_drf_client):
    """CoursePage detail reflects a CMS user turning the outline off."""
    page = CoursePageFactory.create(show_course_outline=False)
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["show_course_outline"] is False


def test_course_page_listing_exposes_show_course_outline(anon_client):
    """The anonymous listing route Learn's product page uses carries the flag."""
    page = CoursePageFactory.create(
        include_in_learn_catalog=True, show_course_outline=False
    )
    resp = anon_client.get(
        reverse("wagtailapi:pages:listing"),
        {"type": "cms.coursepage", "fields": "*"},
    )
    assert resp.status_code == 200
    items = {item["id"]: item for item in resp.json()["items"]}
    assert items[page.id]["show_course_outline"] is False


# --- hubspot_form_id field tests ---


def test_course_page_detail_exposes_hubspot_form_id(user_drf_client):
    """CoursePage detail returns hubspot_form_id and no longer returns show_stay_updated."""
    page = CoursePageFactory.create(hubspot_form_id="course-form-123")
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["hubspot_form_id"] == "course-form-123"
    assert "show_stay_updated" not in body


def test_program_page_detail_exposes_hubspot_form_id(user_drf_client):
    """ProgramPage detail returns hubspot_form_id and no longer returns show_stay_updated."""
    page = ProgramPageFactory.create(hubspot_form_id="program-form-456")
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["hubspot_form_id"] == "program-form-456"
    assert "show_stay_updated" not in body


def test_course_page_detail_exposes_faqs_in_order(user_drf_client):
    """CoursePage detail returns authored FAQs (question + answer) in sort order."""
    page = CoursePageFactory.create()
    first_answer = '<p>First answer with a <a href="https://example.com">link</a>.</p>'
    ProductPageFAQ.objects.create(
        page=page,
        question="Second question?",
        answer="<p>Second answer.</p>",
        sort_order=1,
    )
    ProductPageFAQ.objects.create(
        page=page,
        question="First question?",
        answer=first_answer,
        sort_order=0,
    )
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    faqs = resp.json()["faqs"]
    assert [faq["question"] for faq in faqs] == [
        "First question?",
        "Second question?",
    ]
    assert faqs[0]["answer"] == first_answer
    # id is exposed so the frontend can use it as a stable accordion key.
    assert all(isinstance(faq["id"], int) for faq in faqs)


def test_program_page_detail_exposes_faqs(user_drf_client):
    """ProgramPage detail returns authored FAQs (question + answer)."""
    page = ProgramPageFactory.create()
    ProductPageFAQ.objects.create(
        page=page,
        question="What is this program?",
        answer="<p>Program details.</p>",
    )
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    faqs = resp.json()["faqs"]
    assert len(faqs) == 1
    assert faqs[0]["question"] == "What is this program?"


def test_course_page_detail_faqs_empty_when_none_authored(user_drf_client):
    """CoursePage detail returns an empty faqs list when no FAQs are authored."""
    page = CoursePageFactory.create()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["faqs"] == []


@pytest.mark.skip_nplusone_check  # list endpoint has a pre-existing course N+1
# "*" is the all-fields form the documented catalog routes use, so it must
# prefetch faqs too, not just the explicit "faqs" token.
@pytest.mark.parametrize("fields", ["faqs", "*"])
def test_course_page_listing_faqs_prefetched(user_drf_client, fields):
    """Listing course pages with faqs hits faqs_list once, not once per page."""
    for _ in range(3):
        page = CoursePageFactory.create()
        ProductPageFAQ.objects.create(page=page, question="Q?", answer="<p>A.</p>")
    with CaptureQueriesContext(connection) as captured:
        resp = user_drf_client.get(
            reverse("wagtailapi:pages:listing"),
            {"type": "cms.coursepage", "fields": fields},
        )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 3
    assert all(len(item["faqs"]) == 1 for item in items)
    # One prefetch query for all pages, not one per page.
    faq_queries = [
        q for q in captured.captured_queries if "cms_productpagefaq" in q["sql"]
    ]
    assert len(faq_queries) == 1


def test_course_page_detail_exposes_testimonials_in_order(user_drf_client):
    """CoursePage detail returns authored testimonials in sort order."""
    page = CoursePageFactory.create()
    ProductPageTestimonial.objects.create(
        page=page,
        quote="Second quote.",
        name="Bob",
        title="Engineer, Beta",
        sort_order=1,
    )
    ProductPageTestimonial.objects.create(
        page=page,
        quote="First quote.",
        name="Alice",
        title="Manager, Acme",
        sort_order=0,
    )
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    testimonials = resp.json()["testimonials"]
    assert [t["name"] for t in testimonials] == ["Alice", "Bob"]
    assert testimonials[0]["quote"] == "First quote."
    assert testimonials[0]["title"] == "Manager, Acme"
    # id is exposed so the frontend can use it as a stable list key.
    assert all(isinstance(t["id"], int) for t in testimonials)


def test_program_page_detail_exposes_testimonials(user_drf_client):
    """ProgramPage detail returns authored testimonials."""
    page = ProgramPageFactory.create()
    ProductPageTestimonial.objects.create(
        page=page,
        quote="Great program.",
        name="Carol",
    )
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    testimonials = resp.json()["testimonials"]
    assert len(testimonials) == 1
    assert testimonials[0]["name"] == "Carol"


def test_course_page_detail_testimonials_empty_when_none_authored(user_drf_client):
    """CoursePage detail returns an empty testimonials list when none authored."""
    page = CoursePageFactory.create()
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["testimonials"] == []


def test_testimonial_exposes_date_published(user_drf_client):
    """A testimonial serializes date_published as an ISO date."""
    page = CoursePageFactory.create()
    ProductPageTestimonial.objects.create(
        page=page,
        quote="Dated quote.",
        name="Erin",
        date_published=date(2025, 3, 14),
    )
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["testimonials"][0]["date_published"] == "2025-03-14"


@freeze_time("2025-06-01")
def test_testimonial_date_published_defaults_to_today(user_drf_client):
    """An unset date_published falls back to today."""
    page = CoursePageFactory.create()
    ProductPageTestimonial.objects.create(page=page, quote="Undated.", name="Frank")
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["testimonials"][0]["date_published"] == "2025-06-01"


@freeze_time("2025-06-01")
def test_testimonial_date_published_restamped_by_pre_field_revision():
    """
    A revision saved before this field existed restamps the date on publish.

    modelcluster builds child objects only from the keys present in the stored
    revision JSON, so an absent date_published falls back to the model default
    rather than raising on the NOT NULL column. Any stored date, including the
    migration backfill, is overwritten with today.
    """
    page = CoursePageFactory.create()
    testimonial = ProductPageTestimonial.objects.create(
        page=page,
        quote="Authored long ago.",
        name="Grace",
        date_published=date(2020, 1, 2),
    )

    revision = page.save_revision()
    content = revision.content
    for child in content["testimonials_list"]:
        child.pop("date_published", None)
    revision.content = content
    revision.save()

    revision.as_object().save()

    testimonial.refresh_from_db()
    assert testimonial.date_published == date(2025, 6, 1)


def test_testimonial_image_src_null_without_image(user_drf_client):
    """A testimonial with no image serializes image_src as null."""
    page = CoursePageFactory.create()
    ProductPageTestimonial.objects.create(page=page, quote="No image.", name="Dan")
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    assert resp.json()["testimonials"][0]["image_src"] is None


def test_testimonial_image_src_present_with_image(user_drf_client):
    """A testimonial with an image serializes image_src as a URL string."""
    page = CoursePageFactory.create()
    ProductPageTestimonial.objects.create(
        page=page,
        quote="Has an image.",
        name="Eve",
        image=wagtail_factories.ImageFactory(),
    )
    resp = user_drf_client.get(
        reverse("wagtailapi:pages:detail", kwargs={"pk": page.id})
    )
    assert resp.status_code == 200
    image_src = resp.json()["testimonials"][0]["image_src"]
    assert isinstance(image_src, str)
    assert image_src


@pytest.mark.skip_nplusone_check  # list endpoint has a pre-existing course N+1
# "*" is the all-fields form the documented catalog routes use, so it must
# prefetch testimonials too, not just the explicit "testimonials" token.
@pytest.mark.parametrize("fields", ["testimonials", "*"])
def test_course_page_listing_testimonials_prefetched(user_drf_client, fields):
    """Listing course pages prefetches testimonials and their images.

    Both testimonials and their image FK must be prefetched, so query counts
    stay flat as the number of testimonials per page grows. We measure with one
    testimonial-with-image per page, add two more per page, and assert neither
    the testimonial query count nor the image query count went up.
    """
    pages = [CoursePageFactory.create() for _ in range(2)]

    def image_and_testimonial_query_counts():
        with CaptureQueriesContext(connection) as captured:
            resp = user_drf_client.get(
                reverse("wagtailapi:pages:listing"),
                {"type": "cms.coursepage", "fields": fields},
            )
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert all(t["image_src"] for item in items for t in item["testimonials"])
        testimonial_queries = sum(
            "cms_productpagetestimonial" in q["sql"] for q in captured.captured_queries
        )
        image_queries = sum(
            "wagtailimages_image" in q["sql"] for q in captured.captured_queries
        )
        return testimonial_queries, image_queries

    for page in pages:
        ProductPageTestimonial.objects.create(
            page=page, quote="Q.", name="Person", image=wagtail_factories.ImageFactory()
        )
    before = image_and_testimonial_query_counts()

    for page in pages:
        for _ in range(2):
            ProductPageTestimonial.objects.create(
                page=page,
                quote="Q.",
                name="Person",
                image=wagtail_factories.ImageFactory(),
            )
    after = image_and_testimonial_query_counts()

    # Prefetch means more testimonials/images add no extra queries.
    assert after == before


# --- API key access to test-mode course pages ---


@pytest.fixture
def keyed_client():
    """API client sending a valid API key, with no user authentication."""
    _, key = APIKey.objects.create_key(name="learn-etl")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Api-Key {key}")
    return client


def _course_ids(client):
    resp = client.get(reverse("wagtailapi:pages:listing"), {"type": "cms.coursepage"})
    assert resp.status_code == 200
    return {item["id"] for item in resp.json()["items"]}


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("in_catalog", [True, False])
@pytest.mark.parametrize("ingest", [True, False])
@pytest.mark.parametrize("keyed", [True, False])
def test_course_pages_test_mode_visibility(  # noqa: PLR0913
    anon_client, keyed_client, keyed, ingest, in_catalog, live
):
    """Only a keyed request sees unpublished/uncatalogued pages, and only with ingest on."""
    page = CoursePageFactory.create(
        include_in_learn_catalog=in_catalog,
        ingest_content_files_for_ai=ingest,
        live=live,
    )
    client = keyed_client if keyed else anon_client
    expected = (live and in_catalog) or (keyed and ingest)
    assert (page.id in _course_ids(client)) is expected


def test_keyed_request_returns_latest_saved_draft(keyed_client):
    """An unpublished page's row holds its latest draft, so it is returned as saved."""
    page = CoursePageFactory.create(
        live=False, ingest_content_files_for_ai=True, description="latest draft"
    )
    resp = keyed_client.get(
        reverse("wagtailapi:pages:listing"),
        {"type": "cms.coursepage", "fields": "description"},
    )
    item = next(i for i in resp.json()["items"] if i["id"] == page.id)
    assert item["description"] == "latest draft"


# --- API key access to test-mode program pages ---


def _program_ids(client):
    resp = client.get(reverse("wagtailapi:pages:listing"), {"type": "cms.programpage"})
    assert resp.status_code == 200
    return {item["id"] for item in resp.json()["items"]}


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("in_catalog", [True, False])
@pytest.mark.parametrize("ingest", [True, False])
@pytest.mark.parametrize("keyed", [True, False])
def test_program_pages_test_mode_visibility(  # noqa: PLR0913
    anon_client, keyed_client, keyed, ingest, in_catalog, live
):
    """Only a keyed request sees unpublished/uncatalogued program pages, and only with ingest on."""
    page = ProgramPageFactory.create(
        include_in_learn_catalog=in_catalog,
        ingest_content_files_for_ai=ingest,
        live=live,
    )
    client = keyed_client if keyed else anon_client
    expected = (live and in_catalog) or (keyed and ingest)
    assert (page.id in _program_ids(client)) is expected


@pytest.mark.parametrize("keyed", [True, False])
def test_program_pages_test_mode_skips_the_b2b_filter_only_for_keyed(
    anon_client, keyed_client, keyed
):
    """A keyed request sees a b2b_only test-mode program page; without the key it stays hidden."""
    test_mode = ProgramPageFactory.create(
        live=False, ingest_content_files_for_ai=True, program__b2b_only=True
    )
    plain = ProgramPageFactory.create(
        live=True, include_in_learn_catalog=True, program__b2b_only=True
    )
    ids = _program_ids(keyed_client if keyed else anon_client)
    assert (test_mode.id in ids) is keyed
    assert plain.id not in ids  # b2b_only without the test-mode flag stays hidden


def test_program_test_mode_flag_does_not_expose_course_pages(keyed_client):
    """A keyed program request never returns course pages, whatever their flag"""
    course = CoursePageFactory.create(live=False, ingest_content_files_for_ai=True)
    assert course.id not in _program_ids(keyed_client)


def test_program_page_exposes_ingest_content_files_for_ai(keyed_client):
    """The flag is returned on the program page so Learn can read it"""
    page = ProgramPageFactory.create(live=False, ingest_content_files_for_ai=True)
    resp = keyed_client.get(
        reverse("wagtailapi:pages:listing"),
        {"type": "cms.programpage", "fields": "ingest_content_files_for_ai"},
    )
    item = next(i for i in resp.json()["items"] if i["id"] == page.id)
    assert item["ingest_content_files_for_ai"] is True
