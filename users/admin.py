"""User admin"""

import json

from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as ContribUserAdmin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from django_object_actions import DjangoObjectActions, action
from mitol.common.admin import TimestampedModelAdmin

from b2b.models import UserOrganization
from openedx.models import OpenEdxUser
from users.admin_debug import get_user_debug_context
from users.models import BlockList, LegalAddress, User, UserProfile
from users.retirement import UserRetirementError, retire_user


class UserLegalAddressInline(admin.StackedInline):
    """Admin view for the legal address"""

    model = LegalAddress
    classes = ["collapse"]

    fieldsets = (
        (
            None,
            {
                "fields": (
                    ("first_name", "last_name"),
                    ("street_address_1", "street_address_2"),
                    ("city", "state", "postal_code"),
                    "country",
                )
            },
        ),
    )

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        return False


class UserProfileInline(admin.StackedInline):
    """Admin view for the profile"""

    model = UserProfile
    classes = ["collapse"]

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        return True


_username_warning = """
<div style="background-color: #dc3545; color: #fff; padding: 10px; font-size: 16px; border-radius: 5px; margin-bottom: 10px;">
   <strong>WARNING:</strong><br/>
   Changing this username will require you to apply the same change in edX immediately after.<br /><br>
   Do not make this change unless you can perform the same change to the edX username, or you have someone
   else lined up to do it.
</div>
<div style="background-color: #0088e2; color: #fff; padding: 10px; font-size: 16px; border-radius: 5px;">
   <strong>NOTE:</strong><br/>
   If the user has not been synced to openedx yet, you will need to set Desired Edx Username as well. <br/><br/>
   This is ultimately the source of truth on what value to start with when attempting to create the user.
</div>
"""


class OpenEdxUserInline(admin.StackedInline):
    """Admin view for OpenedxUser"""

    model = OpenEdxUser

    readonly_fields = (
        "has_been_synced",
        "platform",
        "has_sync_error",
        "pretty_sync_error_data",
    )

    exclude = ("sync_error_data",)

    @admin.display(description="Sync Error Data")
    def pretty_sync_error_data(self, instance):
        pretty_json = json.dumps(instance.sync_error_data, indent=4, sort_keys=True)
        return mark_safe(f"<pre>{escape(pretty_json)}</pre>")  # noqa: S308

    can_delete = False
    max_num = 1
    extra = 0

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "edx_username",
                    "desired_edx_username",
                    "has_been_synced",
                    "has_sync_error",
                    "pretty_sync_error_data",
                ),
                "description": _username_warning,
            },
        ),
    )


class UserContractPageInline(admin.TabularInline):
    """Inline to allow modifying the contracts associated with a user"""

    model = User.b2b_contracts.through
    extra = 0
    autocomplete_fields = ("contract_page",)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        """
        Show inactive contracts in the contract dropdown.

        See CourseRunAdmin.formfield_for_foreignkey for the full explanation:
        the choices have to include inactive contracts, or a user already
        linked to one would render with an empty selection here.
        """

        if db_field.name == "contract_page":
            from b2b.models import ContractPage  # noqa: PLC0415

            kwargs["queryset"] = ContractPage.objects.order_by(
                "organization__name", "name"
            )

        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class UserOrganizationInline(admin.TabularInline):
    """Inline to allow modifying the contracts associated with a user"""

    model = UserOrganization
    extra = 0
    readonly_fields = ["added_to_keycloak_at"]


@admin.register(User)
class UserAdmin(DjangoObjectActions, ContribUserAdmin, TimestampedModelAdmin):
    """Admin views for user"""

    include_created_on_in_list = True
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "password",
                    "last_login",
                    "created_on",
                    "hubspot_sync_datetime",
                )
            },
        ),
        (_("Personal Info"), {"fields": ("name", "email", "global_id")}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "is_etl",
                    "groups",
                    "user_permissions",
                ),
                "classes": ["collapse"],
            },
        ),
    )
    list_display = (
        "id",
        "global_id",
        "email",
        "name",
        "is_staff",
        "last_login",
    )
    list_filter = (
        "is_staff",
        "is_superuser",
        "is_active",
        "groups",
        ("global_id", admin.EmptyFieldListFilter),
    )
    search_fields = ("openedx_users__edx_username", "name", "email", "global_id")
    ordering = ("email",)
    readonly_fields = ("last_login", "hubspot_sync_datetime", "global_id")
    inlines = [
        OpenEdxUserInline,
        UserLegalAddressInline,
        UserProfileInline,
        UserOrganizationInline,
        UserContractPageInline,
    ]

    @action(label="Clear Sync Errors", description="Clear OpenedX errors and resync")
    def clear_sync_errors(self, request, obj):  # noqa: ARG002
        obj.openedx_users.update(has_sync_error=False, sync_error_data=None)

    @action(label="Debug View", description="Read-only summary of this user's data")
    def debug_view_link(self, request, obj):  # noqa: ARG002
        return HttpResponseRedirect(reverse("admin:users_user_debug", args=[obj.pk]))

    @action(
        label="Retire User",
        description="Free up this user's email, deactivate them and retire them on edX",
    )
    def retire_user_link(self, request, obj):  # noqa: ARG002
        """Send the admin to the retirement confirmation page"""
        return HttpResponseRedirect(reverse("admin:users_user_retire", args=[obj.pk]))

    change_actions = ["debug_view_link", "clear_sync_errors", "retire_user_link"]

    def get_change_actions(self, request, object_id, form_url):
        actions = super().get_change_actions(request, object_id, form_url)
        if not request.user.is_superuser:
            actions = [name for name in actions if name != "debug_view_link"]
        obj = self.get_object(request, object_id)
        if (
            obj is None
            or not obj.is_active
            or not self.has_change_permission(request, obj)
        ):
            actions = [name for name in actions if name != "retire_user_link"]
        return actions

    def get_urls(self):
        custom = [
            path(
                "<int:user_id>/debug/",
                self.admin_site.admin_view(self.debug_view),
                name="users_user_debug",
            ),
            path(
                "<int:user_id>/retire/",
                self.admin_site.admin_view(self.retire_view),
                name="users_user_retire",
            ),
        ]
        return custom + super().get_urls()

    def debug_view(self, request, user_id):
        """Read-only view of the user's data from across the app"""

        # This pulls together data from many models, so it's superuser-only
        # rather than relying on the per-model view permissions.
        if not request.user.is_superuser:
            raise PermissionDenied

        debug_user = get_object_or_404(User, pk=user_id)

        context = {
            **self.admin_site.each_context(request),
            **get_user_debug_context(debug_user),
            "title": f"User Debug: {debug_user.email}",
            "opts": self.model._meta,  # noqa: SLF001
            "user_change_url": reverse("admin:users_user_change", args=[debug_user.pk]),
        }
        return TemplateResponse(request, "admin/users/user/debug.html", context)

    def retire_view(self, request, user_id):
        """Confirm, then retire the user"""
        retiring_user = get_object_or_404(User, pk=user_id)
        if not self.has_change_permission(request, retiring_user):
            raise PermissionDenied

        change_url = reverse("admin:users_user_change", args=[retiring_user.pk])

        if retiring_user == request.user:
            self.message_user(
                request, "You can't retire your own account.", level=messages.ERROR
            )
            return HttpResponseRedirect(change_url)

        if request.method == "POST":
            try:
                original_email = retire_user(
                    retiring_user,
                    block_email=bool(request.POST.get("block_email")),
                    retire_on_edx=not request.POST.get("skip_edx"),
                )
            except UserRetirementError as exc:
                self.message_user(request, str(exc), level=messages.ERROR)
            else:
                self.log_change(
                    request,
                    retiring_user,
                    f"Retired user; email changed from {original_email}",
                )
                self.message_user(
                    request,
                    f"Retired {original_email}. The email is now {retiring_user.email} "
                    "and can be used by another account.",
                    level=messages.SUCCESS,
                )
            return HttpResponseRedirect(change_url)

        context = {
            **self.admin_site.each_context(request),
            "title": f"Retire user: {retiring_user.email}",
            "opts": self.model._meta,  # noqa: SLF001
            "retiring_user": retiring_user,
            "has_edx_user": retiring_user.openedx_user_exists,
            "user_change_url": change_url,
        }
        return TemplateResponse(request, "admin/users/user/retire.html", context)


@admin.register(BlockList)
class BlockListAdmin(admin.ModelAdmin):
    """Admin for BlockList"""

    model = BlockList
    list_display = ("hashed_email",)

    def has_add_permission(self, request):  # noqa: ARG002
        return False
