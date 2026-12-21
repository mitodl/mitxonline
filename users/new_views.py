"""New Keycloak User views"""

from django.db import transaction

from hubspot_sync.task_helpers import sync_hubspot_user
from users.views import CurrentUserBaseViewSet


class CurrentUserRetrieveUpdateViewSet(CurrentUserBaseViewSet):
    """User retrieve and update viewsets for the current user"""

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            update_result = super().update(request, *args, **kwargs)
            sync_hubspot_user(request.user)
            return update_result
