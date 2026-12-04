"""Tests for openedx models"""

import pytest
from edx_api.course_runs.exceptions import CourseRunAPIError
from requests import HTTPError, Request, Response

from courses.factories import CourseRunFactory
from openedx.constants import COURSE_RUN_CLONE_STATUS_FAILED
from openedx.models import (
    CLONE_ERROR_BODY_MAX_LENGTH,
    CourseRunClone,
    describe_clone_error,
)

STUDIO_ERROR_PAGE = "<!doctype html><title>Studio Server Error | Studio</title>"
EXISTS_JSON = '{"destination_course_id": ["Course run already exists."]}'
LONG_JSON = f'{{"detail": "{"x" * CLONE_ERROR_BODY_MAX_LENGTH}"}}'


class _ErrorWithAnotherResponse(Exception):  # noqa: N818
    response = {"status_code": 500}


def _response(
    status_code, reason, *, url=None, body=STUDIO_ERROR_PAGE, content_type="text/html"
):
    response = Response()
    response.status_code = status_code
    response.reason = reason
    if content_type:
        response.headers["Content-Type"] = content_type
    response._content = body.encode()  # noqa: SLF001
    if url:
        response.request = Request("POST", url).prepare()
    return response


def _clone_api_error(response):
    """Build what edx-api-client raises for a failed clone, with its cause."""
    exc = CourseRunAPIError(
        f"Failed to clone course run: {response.status_code} - {response.text}"
    )
    exc.__cause__ = HTTPError(response=response)
    return exc


def test_describe_clone_error_drops_the_response_body():
    """A Studio 500 is summarized by its status and call, not its HTML page."""
    exc = _clone_api_error(
        _response(
            500,
            "Internal Server Error",
            url="https://studio.example.com/api/v1/course_runs/clone/?x=1",
        )
    )

    assert (
        describe_clone_error(exc)
        == "CourseRunAPIError: edX returned HTTP 500 Internal Server Error for POST /api/v1/course_runs/clone/"
    )


@pytest.mark.django_db
def test_mark_error_stores_the_summary_not_the_error_page():
    """A run whose clone hit a Studio 500 records the summary, not the HTML."""
    clone = CourseRunClone.objects.create(
        course_run=CourseRunFactory.create(),
        source_courseware_id="course-v1:MITx+BASE+1T2099",
    )
    exc = _clone_api_error(
        _response(
            500,
            "Internal Server Error",
            url="https://studio.example.com/api/v1/course_runs/clone/",
        )
    )

    clone.mark_error(exc, final=True)

    clone.refresh_from_db()
    assert clone.status == COURSE_RUN_CLONE_STATUS_FAILED
    assert (
        clone.error
        == "CourseRunAPIError: edX returned HTTP 500 Internal Server Error for POST /api/v1/course_runs/clone/"
    )


@pytest.mark.parametrize("content_type", ["text/plain", None])
def test_describe_clone_error_drops_markup_without_an_html_content_type(content_type):
    """An error page sent as text/plain, or with no Content-Type, is still dropped."""
    exc = _clone_api_error(
        _response(500, "Internal Server Error", content_type=content_type)
    )

    assert (
        describe_clone_error(exc)
        == "CourseRunAPIError: edX returned HTTP 500 Internal Server Error"
    )


@pytest.mark.parametrize(
    ("body", "content_type", "shown"),
    [
        (EXISTS_JSON, "application/json", EXISTS_JSON),
        ("Course run already exists.", "text/plain", "Course run already exists."),
        ("Course run already exists.", None, "Course run already exists."),
        (
            "x" * CLONE_ERROR_BODY_MAX_LENGTH,
            "text/plain",
            "x" * CLONE_ERROR_BODY_MAX_LENGTH,
        ),
        (
            LONG_JSON,
            "application/json",
            f"{LONG_JSON[:CLONE_ERROR_BODY_MAX_LENGTH]}…",
        ),
    ],
)
def test_describe_clone_error_keeps_a_body_that_is_not_html(body, content_type, shown):
    """EdX's reason for refusing a request is kept, cut to a readable length."""
    exc = _clone_api_error(
        _response(400, "Bad Request", body=body, content_type=content_type)
    )

    assert (
        describe_clone_error(exc)
        == f"CourseRunAPIError: edX returned HTTP 400 Bad Request: {shown}"
    )


def test_describe_clone_error_without_a_body():
    """A response with an empty body ends at the status."""
    exc = _clone_api_error(
        _response(400, "Bad Request", body="", content_type="application/json")
    )

    assert (
        describe_clone_error(exc)
        == "CourseRunAPIError: edX returned HTTP 400 Bad Request"
    )


def test_describe_clone_error_http_error_without_request():
    """An HTTPError carrying its own response is summarized the same way."""
    exc = HTTPError(response=_response(502, "Bad Gateway"))

    assert describe_clone_error(exc) == "HTTPError: edX returned HTTP 502 Bad Gateway"


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("Course already exists in edX"),
        HTTPError("500 Server Error"),
        CourseRunAPIError("Failed to get course run: 404"),
        _ErrorWithAnotherResponse("refused"),
    ],
)
def test_describe_clone_error_without_response(exc):
    """An error with no HTTP response keeps its message."""
    assert describe_clone_error(exc) == f"{type(exc).__name__}: {exc}"
