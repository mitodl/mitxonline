"""Tests for test utils"""

import pytest

from main.test_utils import MockResponse, assert_drf_json_equal, assert_not_raises


def test_assert_not_raises_none():
    """
    assert_not_raises should do nothing if no exception is raised
    """
    with assert_not_raises():
        pass


def test_assert_not_raises_exception(mocker):
    """assert_not_raises should fail the test"""
    # Here there be dragons
    fail_mock = mocker.patch("pytest.fail", autospec=True)
    with assert_not_raises():
        raise TabError
    assert fail_mock.called is True


def test_assert_not_raises_failure():
    """assert_not_raises should reraise an AssertionError"""
    with pytest.raises(AssertionError):  # noqa: SIM117
        with assert_not_raises():
            assert 1 == 2  # noqa: PLR0133


def test_assert_drf_json_equall():
    """Asserts that objects are equal in JSON"""
    assert_drf_json_equal({"a": 1}, {"a": 1})
    assert_drf_json_equal(2, 2)
    assert_drf_json_equal([2], [2])


@pytest.mark.parametrize("ignore_order", [True, False])
@pytest.mark.parametrize(
    ("obj1", "obj2"),
    [
        ({"a": 1}, {"a": 2}),
        ({"a": 1}, {"a": 1, "b": 2}),
        ({"a": [{"b": 1}, {"b": 2}]}, {"a": [{"b": 1}, {"b": 3}]}),
        (2, "2"),
        # deepdiff 8 reported these as equal unless ignore_order was set
        ([True], [1]),
        ([1.0], [1]),
    ],
)
def test_assert_drf_json_equal_fails_on_difference(obj1, obj2, ignore_order):
    """assert_drf_json_equal must fail the test when the values differ"""
    with pytest.raises(pytest.fail.Exception, match="Values differ"):
        assert_drf_json_equal(obj1, obj2, ignore_order=ignore_order)


def test_assert_drf_json_equal_ignore_order():
    """List order only matters when ignore_order is False"""
    nested = {"a": [{"b": 1}, {"b": 2}]}
    reordered = {"a": [{"b": 2}, {"b": 1}]}
    assert_drf_json_equal(nested, reordered, ignore_order=True)
    with pytest.raises(pytest.fail.Exception, match="Values differ"):
        assert_drf_json_equal(nested, reordered)


@pytest.mark.parametrize(
    "content,expected_content,expected_json",  # noqa: PT006
    [
        ['{"test": "content"}', '{"test": "content"}', {"test": "content"}],  # noqa: PT007
        [{"test": "content"}, '{"test": "content"}', {"test": "content"}],  # noqa: PT007
        [["test", "content"], '["test", "content"]', ["test", "content"]],  # noqa: PT007
        [123, "123", 123],  # noqa: PT007
    ],
)
def test_mock_response(content, expected_content, expected_json):
    """Assert MockResponse returns correct values"""
    response = MockResponse(content, 404)
    assert response.status_code == 404
    assert response.content == expected_content
    assert response.json() == expected_json
