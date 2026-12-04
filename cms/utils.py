import bleach
from django.conf import settings
from django.urls import reverse


def get_page_editing_url(page_id: int) -> str:
    """
    Return the URL for editing a Wagtail page with the given ID.
    """
    return (
        f"{settings.SITE_BASE_URL.rstrip('/')}"
        f"{reverse('wagtailadmin_pages:edit', args=[page_id])}"
    )


def strip_html(text: str) -> str:
    """
    Return text with all markup removed, for API fields that carry plain text.

    The result is still HTML-escaped (``&`` comes back as ``&amp;``), and the
    text inside ``<script>`` and ``<style>`` elements is kept.
    """
    return bleach.clean(text, tags=set(), strip=True)
