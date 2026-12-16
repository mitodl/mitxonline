"""project URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/2.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path, re_path
from oauth2_provider.urls import base_urlpatterns, oidc_urlpatterns
from wagtail import urls as wagtail_urls
from wagtail.admin import urls as wagtailadmin_urls
from wagtail.documents import urls as wagtaildocs_urls

from cms.views import instructor_page
from cms.wagtail_api.urls import api_router as wagtail_api_router
from main.views import (
    cms_signin_redirect_to_site_signin,
    create_account_redirect,
    dashboard,
    index,
    learner_record,
    refine,
    shared_learner_record,
    staff_dashboard_signin_redirect_to_site_signin,
)

urlpatterns = [
    # NOTE: we only bring in base_urlpatterns so applications can only be created via django-admin
    path(
        "oauth2/",
        include(
            (base_urlpatterns + oidc_urlpatterns, "oauth2_provider"),
            namespace="oauth2_provider",
        ),
    ),
    path("admin/", admin.site.urls),
    path("robots.txt", include("robots.urls")),
    path("", include("openapi.urls")),
    path("", include("main.urls_healthcheck")),
    path("", include("authentication.urls")),
    path("", include("openedx.urls")),
    path("", include("users.urls")),
    path("", include("courses.urls")),
    path("", include("ecommerce.urls")),
    path("", include("flexiblepricing.urls")),
    path("", include("mitol.google_sheets.urls")),
    path("", include("b2b.urls")),
    path("", include("mitol.scim.urls")),
    path("", include("mitol.mail.urls")),
    re_path(r"^dashboard/", dashboard, name="user-dashboard"),
    # Staff dashboard authentication redirect
    path(
        "staff-dashboard/",
        staff_dashboard_signin_redirect_to_site_signin,
        name="staff-dashboard-login",
    ),
    re_path(r"^staff-dashboard/.*", refine, name="staff-dashboard"),
    path("create-account/", create_account_redirect, name="signup"),
    path("create-profile/", index, name="profile-details"),
    path("create-profile-extra/", index, name="profile-details-extra"),
    path("profile/", index, name="view-profile"),
    path("profile/edit/", index, name="edit-profile"),
    re_path(r"^account-settings/", index, name="account-settings"),
    re_path(r"^cart/.*", index, name="cart"),
    re_path(r"^orders/history/.*", index, name="order-history"),
    re_path(r"^orders/receipt/.*", index, name="order-receipt"),
    path(
        "records/shared/<uuid:share_uuid>/",
        shared_learner_record,
        name="shared-learner-record",
    ),
    path("records/<int:program_id>/", learner_record, name="learner-record"),
    re_path(r"^catalog/", index, name="catalog"),
    path("api/instructor/<int:pk>/", instructor_page, name="cms_instructor_page"),
    # Wagtail
    re_path(
        r"^cms/login", cms_signin_redirect_to_site_signin, name="wagtailadmin_login"
    ),
    path("cms/", include(wagtailadmin_urls)),
    path("documents/", include(wagtaildocs_urls)),
    path("api/v2/", wagtail_api_router.urls),
    path("", include(wagtail_urls)),
    path("", include("cms.urls")),
] + (
    static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    + static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
)

handler500 = "main.views.handler500"
handler404 = "main.views.handler404"

if settings.DEBUG:
    import debug_toolbar  # pylint: disable=wrong-import-position, wrong-import-order

    urlpatterns += [
        path("__debug__/", include(debug_toolbar.urls)),
    ]
