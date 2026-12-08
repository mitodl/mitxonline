"""New Keycloak User views"""

from django.db import transaction
from rest_framework import mixins, viewsets
from rest_framework.permissions import IsAuthenticated

from hubspot_sync.task_helpers import sync_hubspot_user
from main.versioning import V0Versioning
from users.serializers import UserSerializer


class CurrentUserRetrieveUpdateViewSet(
    mixins.UpdateModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """User retrieve and update viewsets for the current user"""

    versioning_class = V0Versioning
    serializer_class = UserSerializer

    def get_permissions(self):
        """Anyone may read the current user; only an authenticated user may update it"""
        if self.action in ("update", "partial_update"):
            return [IsAuthenticated()]
        return []

    def get_object(self):
        """Returns the current request user"""
        # NOTE: this may be a logged in or anonymous user
        return self.request.user

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            update_result = super().update(request, *args, **kwargs)
            sync_hubspot_user(request.user)
            return update_result
