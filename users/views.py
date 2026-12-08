"""User views"""

import logging

import pycountry
from django.conf import settings
from django.db import transaction
from oauth2_provider.contrib.rest_framework import IsAuthenticatedOrTokenHasScope
from rest_framework import mixins, status, viewsets
from rest_framework.authentication import SessionAuthentication
from rest_framework.filters import SearchFilter
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response

from hubspot_sync.task_helpers import sync_hubspot_user
from main import features
from main.permissions import UserIsOwnerPermission
from main.versioning import V0Versioning
from main.views import RefinePagination
from openedx import tasks
from users.models import User
from users.serializers import (
    CountrySerializer,
    PublicUserSerializer,
    StaffDashboardUserSerializer,
    UserSerializer,
)

log = logging.getLogger(__name__)


class UserRetrieveViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """User retrieve viewsets"""

    versioning_class = V0Versioning
    queryset = User.objects.all()
    serializer_class = PublicUserSerializer
    permission_classes = [IsAuthenticatedOrTokenHasScope, UserIsOwnerPermission]
    required_scopes = ["user"]


class CurrentUserUpdatePermissionMixin:
    """Anyone may read the current user; only an authenticated user may update it"""

    def get_permissions(self):
        """Require authentication for update and partial_update only"""
        if self.action in ("update", "partial_update"):
            return [IsAuthenticated()]
        return []


class CurrentUserRetrieveUpdateViewSet(
    CurrentUserUpdatePermissionMixin,
    mixins.UpdateModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """User retrieve and update viewsets for the current user"""

    versioning_class = V0Versioning
    # NOTE: this is a separate viewset from UserRetrieveViewSet because of the differences in permission requirements
    serializer_class = UserSerializer

    def get_object(self):
        """Returns the current request user"""
        # NOTE: this may be a logged in or anonymous user
        return self.request.user

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            user_name = request.user.name
            update_result = super().update(request, *args, **kwargs)

            ignore_edx_failures = settings.FEATURES.get(
                features.IGNORE_EDX_FAILURES, False
            )

            if user_name != request.data.get("name"):
                try:
                    tasks.change_edx_user_name_async.delay(request.user.id)
                except Exception:  # pylint: disable=broad-except
                    log.exception(
                        "Failed to queue edX user name change task for user: %s",
                        request.user.id,
                    )
                    if not ignore_edx_failures:
                        raise

            try:
                tasks.update_edx_user_profile.delay(request.user.id)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "Failed to queue edX user profile update task for user: %s",
                    request.user.id,
                )
                if not ignore_edx_failures:
                    raise

            sync_hubspot_user(request.user)
            return update_result


class UserInfoViewSet(CurrentUserRetrieveUpdateViewSet):
    """
    User info viewset for the open edx OAuth, extends CurrentUserRetrieveUpdateViewSet
    """

    versioning_class = V0Versioning

    def retrieve(self, request, *args, **kwargs):
        """
        Retrieve the current user's info only if they have an edx_username, otherwise return 409

        This is to prevent issues with Open edX OAuth client that expect an edx_username to be present
        """
        user = self.get_object()
        if user.is_authenticated and user.edx_username:
            return super().retrieve(request, *args, **kwargs)
        return Response(
            {"error": "User has no edx_username."}, status=status.HTTP_409_CONFLICT
        )


class CountriesStatesViewSet(viewsets.GenericViewSet, GenericAPIView):
    """Retrieve viewset of countries, with states/provinces for US and Canada"""

    versioning_class = V0Versioning
    permission_classes = []
    serializer_class = CountrySerializer

    def get_queryset(self):
        """Get list of countries ordered by name"""
        return sorted(pycountry.countries, key=lambda country: country.name)

    def list(self, request):  # pylint:disable=unused-argument  # noqa: ARG002
        """Get generator for countries/states list"""
        queryset = self.get_queryset()
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


class UsersViewSet(viewsets.ReadOnlyModelViewSet):
    """Provides an API for listing system users. This is for the staff
    dashboard.
    """

    versioning_class = V0Versioning
    serializer_class = StaffDashboardUserSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAdminUser]
    pagination_class = RefinePagination
    filter_backends = [SearchFilter]
    search_fields = ["username", "name", "email"]
    queryset = User.objects.all()
