"""Tests for cms utils"""

import pytest

from cms.utils import strip_html


# The expected values are what bleach 6.4.0 returns. They pin the current
# behaviour so that replacing bleach changes these literals on purpose, not
# by accident.
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("plain text", "plain text"),
        ("<p>Intro <b>bold</b> and <i>italic</i></p>", "Intro bold and italic"),
        ("<script>alert('x')</script>after", "alert('x')after"),
        ("<style>p { color: red }</style>styled", "p { color: red }styled"),
        ("<div><p>nested <span>deep</span></p></div>", "\nnested deep"),
        ("<p>unclosed <b>bold", "unclosed bold"),
        ("before<!-- a comment -->after", "beforeafter"),
        ("line one<br>line two", "line oneline two"),
        (
            "Fish &amp; chips &lt;3 a&nbsp;b",
            "Fish &amp; chips &lt;3 a&nbsp;b",
        ),
        ("AT&T < 5 > 3", "AT&amp;T &lt; 5 &gt; 3"),
        ('<a href="javascript:alert(1)">click</a>', "click"),
        ('<img src=x onerror="alert(1)">img', "img"),
        # Malformed markup: where another sanitizer is most likely to differ.
        ("<nottag <b>text</b>", "text"),
        ("Économie — 学习 ✓", "Économie — 学习 ✓"),
    ],
)
def test_strip_html(text, expected):
    """strip_html removes all markup and keeps the text, still HTML-escaped."""
    assert strip_html(text) == expected
