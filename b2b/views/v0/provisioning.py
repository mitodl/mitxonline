"""
Staff-only B2B provisioning API (v0).

The runtime replacement for onboarding a customer by opening a Pulumi PR
against ol-infrastructure's olapps.py, and for waiting up to
KEYCLOAK_ORG_SYNC_FREQUENCY seconds for the organization to appear in MITx
Online. See docs/source/b2b/provisioning_api.md.

Everything here is staff-only, reads included: an organization's identity
providers, their metadata and the audit trail are partner configuration, not
something any signed-in learner should be able to list. b2b.permissions'
IsOrganizationManager is deliberately not used: an org manager is a
customer-side role and must not be able to provision. The partner-facing
wizard (C2) gets its own permission class scoped by invite token.
"""

import logging

import django_filters
from authlib.integrations.base_client.errors import OAuthError
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from opaque_keys import InvalidKeyError
from requests.exceptions import RequestException
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework_extensions.mixins import NestedViewSetMixin

from b2b.constants import ONBOARDING_STATE_CHOICES
from b2b.contracts import (
    add_contract_variant_set,
    add_courseware_to_contract,
    clear_sheet_locations,
    create_contract,
    expire_unused_enrollment_codes,
    get_contract_setup_status,
    get_contract_variant_coverage,
    queue_enrollment_code_check_if_required,
    remove_courseware_from_contract,
    retry_contract_setup,
    set_contract_program_order,
    sync_contract_variants,
    update_contract_variant_set,
)
from b2b.exceptions import (
    AliasCollisionError,
    ContractProgramOrderError,
    ContractVariantError,
    IdentityProviderPulumiManagedError,
    InvalidLifecycleTransitionError,
    OrganizationKeyPrefixInUseError,
    OrganizationNameCollisionError,
    OrganizationNotProvisionedError,
    OrphanedKeycloakOrganizationError,
    SourceCourseIncompleteError,
)
from b2b.models import (
    ContractPage,
    DiscountContractAttachmentRedemption,
    OrganizationIdentityProvider,
    OrganizationPage,
)
from b2b.provisioning import (
    KeycloakConnection,
    create_identity_provider,
    create_organization,
    delete_identity_provider,
    get_identity_provider_attribute_maps,
    parse_identity_provider_metadata,
    refresh_identity_provider_metadata,
    set_onboarding_state,
    set_organization_logo,
    transition_identity_provider,
    update_identity_provider,
    update_organization,
)
from b2b.serializers.v0.manager import (
    BulkAssignRequestSerializer,
    BulkAssignResultSerializer,
    ManagerEnrollmentCodeSerializer,
)
from b2b.serializers.v0.provisioning import (
    ContractCoursewareSerializer,
    ContractProgramOrderSerializer,
    ContractSetupStatusSerializer,
    ContractVariantSetSerializer,
    ContractVariantSyncSerializer,
    CoursewareAdditionSerializer,
    CreateContractSerializer,
    CreateContractVariantSetSerializer,
    CreateIdentityProviderSerializer,
    CreateOrganizationSerializer,
    ExpiredEnrollmentCodeSerializer,
    IdentityProviderTransitionSerializer,
    OrganizationIdentityProviderDetailSerializer,
    OrganizationIdentityProviderSerializer,
    OrganizationLogoSerializer,
    OrganizationOnboardingSerializer,
    OrganizationProvisioningAuditSerializer,
    ParseMetadataSerializer,
    ProvisionedContractSerializer,
    ProvisionedOrganizationSerializer,
    RemoveContractCoursewareSerializer,
    RemovedContractRunSerializer,
    SetOnboardingStateSerializer,
    UpdateContractSerializer,
    UpdateContractVariantSetSerializer,
    UpdateIdentityProviderSerializer,
    UpdateOrganizationSerializer,
)
from b2b.views.v0.manager import (
    ManagerContractOrgPagination,
    bulk_assign_enrollment_codes,
)
from courses.api import resolve_courseware_object_from_id
from courses.models import CourseRun
from main.versioning import V0Versioning
from main.views import RefinePagination

log = logging.getLogger(__name__)

DetailSerializer = inline_serializer(
    name="ProvisioningDetailSerializer",
    fields={"detail": serializers.CharField()},
)


class ProvisioningExceptionMixin:
    """
    Turn the provisioning failure modes into the responses the spec calls for.

    A Keycloak call that fails becomes a 502 rather than a 500: our records are
    intact and the operator's next move is to retry, not to open a ticket
    against MITx Online.
    """

    def handle_exception(self, exc):
        """Map provisioning exceptions onto HTTP responses."""

        if isinstance(
            exc,
            AliasCollisionError
            | IdentityProviderPulumiManagedError
            | OrganizationKeyPrefixInUseError
            | OrganizationNameCollisionError
            | OrganizationNotProvisionedError,
        ):
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        if isinstance(exc, InvalidLifecycleTransitionError):
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if isinstance(exc, OrphanedKeycloakOrganizationError):
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        # RequestException covers HTTPError as well as a connection error or a
        # timeout, and bootstrapping the client raises OAuthError when the
        # token request fails.
        if isinstance(exc, RequestException | OAuthError):
            log.exception("Keycloak call failed during provisioning")
            return Response(
                {"detail": "The Keycloak admin API call failed."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return super().handle_exception(exc)


class ProvisionedOrganizationFilterSet(django_filters.FilterSet):
    """Filters for the staff organization list."""

    q = django_filters.CharFilter(
        method="search", label="Search by name or org key, case-insensitively."
    )
    onboarding_state = django_filters.ChoiceFilter(
        field_name="onboarding__state", choices=ONBOARDING_STATE_CHOICES
    )

    def search(self, queryset, name, value):  # noqa: ARG002
        """Match the name or org key."""

        return queryset.filter(Q(name__icontains=value) | Q(org_key__icontains=value))

    class Meta:
        model = OrganizationPage
        fields = ["q", "onboarding_state"]


class OrganizationProvisioningViewSet(
    ProvisioningExceptionMixin,
    viewsets.GenericViewSet,
):
    """Provision and inspect B2B organizations."""

    versioning_class = V0Versioning
    permission_classes = [IsAdminUser]
    serializer_class = ProvisionedOrganizationSerializer
    lookup_field = "org_key"
    lookup_url_kwarg = "org_key"
    queryset = (
        OrganizationPage.objects.select_related("onboarding")
        .prefetch_related("identity_providers")
        .annotate(
            annotated_contract_runs_exist=Exists(
                OrganizationPage.contract_runs(
                    OuterRef("pk"), OuterRef("org_key_prefix"), OuterRef("org_key")
                )
            )
        )
        .order_by("name")
    )
    pagination_class = RefinePagination
    filter_backends = [django_filters.rest_framework.DjangoFilterBackend]
    filterset_class = ProvisionedOrganizationFilterSet

    def _reloaded(self, organization):
        """Read an organization a provisioning call returned back through the queryset."""

        return self.get_queryset().get(pk=organization.pk)

    def _with_keycloak(self, organization, connection=None):
        """
        Attach the organization's live Keycloak representation to the instance.

        Domains and the post-login redirect live only in Keycloak, so a
        response that did not read them back would be reporting what we asked
        for rather than what is there.
        """

        if organization.sso_organization_id:
            connection = connection or KeycloakConnection()
            organization.keycloak_organization = connection.organizations.get(
                organization.sso_organization_id
            )

        return organization

    def list(self, request):  # noqa: ARG002
        """
        List organizations, without asking Keycloak about each one.

        domains and redirect_url live only in Keycloak, so they are null here;
        retrieve an organization to see them. One admin call per row would make
        the list as slow as the realm is large.
        """

        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)

        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @extend_schema(
        request=CreateOrganizationSerializer,
        responses={
            201: ProvisionedOrganizationSerializer,
            409: DetailSerializer,
            502: DetailSerializer,
        },
    )
    def create(self, request):
        """
        Provision a new organization.

        Writes the Keycloak organization first, then the OrganizationPage and
        its onboarding record in one transaction, compensating by deleting the
        Keycloak organization if that transaction fails.
        """

        request_serializer = CreateOrganizationSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        connection = KeycloakConnection()
        organization = create_organization(
            connection=connection,
            actor=request.user,
            **request_serializer.validated_data,
        )

        return Response(
            self.get_serializer(
                self._with_keycloak(self._reloaded(organization), connection)
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        responses={200: ProvisionedOrganizationSerializer, 502: DetailSerializer}
    )
    def retrieve(self, request, org_key=None):  # noqa: ARG002
        """Return an organization, including what Keycloak currently holds."""

        organization = self.get_object()

        return Response(self.get_serializer(self._with_keycloak(organization)).data)

    @extend_schema(
        request=UpdateOrganizationSerializer,
        responses={
            200: ProvisionedOrganizationSerializer,
            400: DetailSerializer,
            409: DetailSerializer,
            502: DetailSerializer,
        },
    )
    def partial_update(self, request, org_key=None):  # noqa: ARG002
        """Update an organization in both systems. org_key cannot change."""

        organization = self.get_object()

        request_serializer = UpdateOrganizationSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        connection = KeycloakConnection()
        organization = update_organization(
            organization,
            connection=connection,
            actor=request.user,
            **request_serializer.validated_data,
        )

        return Response(
            self.get_serializer(
                self._with_keycloak(self._reloaded(organization), connection)
            ).data
        )

    @extend_schema(
        request={"multipart/form-data": OrganizationLogoSerializer},
        responses={200: ProvisionedOrganizationSerializer},
    )
    @action(detail=True, methods=["put"], parser_classes=[MultiPartParser])
    def logo(self, request, org_key=None):  # noqa: ARG002
        """
        Replace the organization's logo.

        The logo is stored only in MITx Online, so this works for an
        organization with no Keycloak record, and the response does not read
        domains or redirect_url from Keycloak (they are null, as in the list).
        """

        organization = self.get_object()

        request_serializer = OrganizationLogoSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        organization = set_organization_logo(
            organization,
            request_serializer.validated_data["logo"],
            actor=request.user,
        )

        return Response(self.get_serializer(self._reloaded(organization)).data)

    @extend_schema(request=None, responses={200: ProvisionedOrganizationSerializer})
    @logo.mapping.delete
    def delete_logo(self, request, org_key=None):  # noqa: ARG002
        """Remove the organization's logo."""

        organization = set_organization_logo(
            self.get_object(), None, actor=request.user
        )

        return Response(self.get_serializer(self._reloaded(organization)).data)

    @extend_schema(
        request=SetOnboardingStateSerializer,
        responses={200: OrganizationOnboardingSerializer},
    )
    @action(detail=True, methods=["post"])
    def onboarding(self, request, org_key=None):  # noqa: ARG002
        """
        Record where this organization is in the onboarding sequence.

        Descriptive only. Nothing in this API gates on the state; it exists so
        a human can answer "what is left for this customer" without reading
        four systems.
        """

        organization = self.get_object()

        request_serializer = SetOnboardingStateSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        onboarding = set_onboarding_state(
            organization,
            request_serializer.validated_data["state"],
            notes=request_serializer.validated_data.get("notes"),
            actor=request.user,
        )

        return Response(OrganizationOnboardingSerializer(onboarding).data)

    @extend_schema(
        request=None,
        responses={200: OrganizationProvisioningAuditSerializer(many=True)},
    )
    @action(
        detail=True,
        methods=["get"],
        filter_backends=[],
        pagination_class=RefinePagination,
    )
    def events(self, request, org_key=None):  # noqa: ARG002
        """
        Return the organization's provisioning changes, newest first.

        The review trail for partner SSO config now that changes are API calls
        rather than reviewed Pulumi PRs.
        """

        organization = self.get_object()
        page = self.paginate_queryset(
            organization.provisioning_audits.select_related("acting_user").order_by(
                "-created_on", "-id"
            )
        )

        return self.get_paginated_response(
            OrganizationProvisioningAuditSerializer(page, many=True).data
        )


@extend_schema(
    parameters=[
        # The nested router names the parent lookup after the ORM path it
        # filters on, which is not a field on OrganizationIdentityProvider, so
        # spectacular cannot infer its type.
        OpenApiParameter(
            name="parent_lookup_organization__org_key",
            type=OpenApiTypes.STR,
            location=OpenApiParameter.PATH,
            description="The organization's org key.",
        )
    ]
)
class IdentityProviderProvisioningViewSet(
    ProvisioningExceptionMixin,
    NestedViewSetMixin,
    viewsets.GenericViewSet,
):
    """Provision and manage an organization's identity providers."""

    versioning_class = V0Versioning
    permission_classes = [IsAdminUser]
    serializer_class = OrganizationIdentityProviderSerializer
    lookup_field = "alias"
    lookup_url_kwarg = "alias"
    queryset = OrganizationIdentityProvider.objects.select_related("organization")

    def _organization(self):
        """Return the organization this route is nested under."""

        return get_object_or_404(
            OrganizationPage,
            org_key=self.kwargs["parent_lookup_organization__org_key"],
        )

    @extend_schema(responses={200: OrganizationIdentityProviderSerializer(many=True)})
    def list(self, request, **kwargs):  # noqa: ARG002
        """
        List the organization's identity providers.

        Resolve the parent first so an unknown org_key is a 404 rather than an
        empty list. A mistyped key otherwise reads as "this organization has no
        identity providers", which is the wrong answer to act on.
        """

        self._organization()

        return Response(self.get_serializer(self.get_queryset(), many=True).data)

    @extend_schema(
        responses={
            200: OrganizationIdentityProviderDetailSerializer,
            502: DetailSerializer,
        }
    )
    def retrieve(self, request, alias=None, **kwargs):  # noqa: ARG002
        """Return an identity provider, including its attribute mappers."""

        identity_provider = self.get_object()
        (
            identity_provider.attribute_map,
            identity_provider.attribute_name_map,
        ) = get_identity_provider_attribute_maps(identity_provider)

        return Response(
            OrganizationIdentityProviderDetailSerializer(identity_provider).data
        )

    @extend_schema(
        request=CreateIdentityProviderSerializer,
        responses={
            201: OrganizationIdentityProviderSerializer,
            409: DetailSerializer,
            502: DetailSerializer,
        },
    )
    def create(self, request, **kwargs):  # noqa: ARG002
        """
        Provision an identity provider and link it to the organization.

        The IdP lands in `draft`, which is disabled in Keycloak. Nobody can
        reach it until it is transitioned to `testing`.
        """

        request_serializer = CreateIdentityProviderSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        payload = dict(request_serializer.validated_data)
        payload.pop("discovery_url", None)

        identity_provider = create_identity_provider(
            self._organization(), actor=request.user, **payload
        )

        return Response(
            self.get_serializer(identity_provider).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=UpdateIdentityProviderSerializer,
        responses={
            200: OrganizationIdentityProviderSerializer,
            400: DetailSerializer,
            502: DetailSerializer,
        },
    )
    def partial_update(self, request, alias=None, **kwargs):  # noqa: ARG002
        """
        Update an identity provider in place.

        Without this, rotating a partner's OIDC client secret or fixing a
        mapper means deleting the IdP and creating it again, and Keycloak's
        delete takes every user's federated identity link with it.
        """

        identity_provider = self.get_object()

        request_serializer = UpdateIdentityProviderSerializer(
            data=request.data,
            context={"protocol": identity_provider.protocol},
        )
        request_serializer.is_valid(raise_exception=True)

        identity_provider = update_identity_provider(
            identity_provider,
            actor=request.user,
            **request_serializer.validated_data,
        )

        return Response(self.get_serializer(identity_provider).data)

    @extend_schema(responses={204: None, 502: DetailSerializer})
    def destroy(self, request, alias=None, **kwargs):  # noqa: ARG002
        """
        Unlink and delete an identity provider.

        Destructive beyond this API: Keycloak deletes every user's federated
        identity link to the provider along with it, so everyone who has signed
        in through it re-links on their next login. Prefer PATCH.
        """

        delete_identity_provider(self.get_object(), actor=request.user)

        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=None,
        responses={
            200: OrganizationIdentityProviderSerializer,
            502: DetailSerializer,
        },
    )
    @action(detail=True, methods=["post"], url_path="refresh-metadata")
    def refresh_metadata(self, request, alias=None, **kwargs):  # noqa: ARG002
        """
        Re-fetch the partner's metadata and store what came back.

        On failure the stored artifact is left untouched, which is the whole
        reason it is stored.
        """

        return Response(
            self.get_serializer(
                refresh_identity_provider_metadata(
                    self.get_object(), actor=request.user
                )
            ).data
        )

    @extend_schema(
        request=IdentityProviderTransitionSerializer,
        responses={
            200: OrganizationIdentityProviderSerializer,
            400: DetailSerializer,
            502: DetailSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def transition(self, request, alias=None, **kwargs):  # noqa: ARG002
        """
        Move the identity provider's lifecycle state.

        The only mover, and it writes Keycloak's enabled flag in the same
        operation so the two cannot drift. draft -> active is rejected: an IdP
        goes live only after somebody has logged in through it.
        """

        request_serializer = IdentityProviderTransitionSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        identity_provider = transition_identity_provider(
            self.get_object(),
            request_serializer.validated_data["state"],
            actor=request.user,
        )

        return Response(self.get_serializer(identity_provider).data)


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_organization__org_key",
            type=OpenApiTypes.STR,
            location=OpenApiParameter.PATH,
            description="The organization's org key.",
        )
    ]
)
class ContractProvisioningViewSet(NestedViewSetMixin, viewsets.GenericViewSet):
    """
    Set up an organization's contracts (capability C3).

    Replaces running b2b_contract, b2b_courseware, b2b_codes and
    check_contract_variant by hand. A write returns once MITx Online's rows
    exist. edX clones and enrollment codes follow in Celery, and setup-status
    reports them.

    IsAdminUser for reads as well as writes, unlike the organization routes:
    the codes routes return redeemable enrollment codes.
    """

    versioning_class = V0Versioning
    permission_classes = [IsAdminUser]
    serializer_class = ProvisionedContractSerializer
    pagination_class = ManagerContractOrgPagination
    queryset = ContractPage.objects.prefetch_related(
        "contract_programs__program"
    ).order_by("id")

    def _organization(self):
        """Return the organization this route is nested under."""

        return get_object_or_404(
            OrganizationPage,
            org_key=self.kwargs["parent_lookup_organization__org_key"],
        )

    def _courseware(self, courseware_id):
        """Resolve a readable ID to a program, course or run, or 404."""

        courseware = resolve_courseware_object_from_id(courseware_id)
        if courseware is None:
            msg = f"No program, course or course run has the ID {courseware_id}."
            raise NotFound(msg)
        return courseware

    @extend_schema(responses={200: ProvisionedContractSerializer(many=True)})
    def list(self, request, **kwargs):  # noqa: ARG002
        """
        List the organization's contracts.

        An unknown org_key is a 404, not an empty list.
        """

        self._organization()

        return self.get_paginated_response(
            self.get_serializer(
                self.paginate_queryset(self.get_queryset()), many=True
            ).data
        )

    @extend_schema(
        request=CreateContractSerializer,
        responses={201: ProvisionedContractSerializer},
    )
    def create(self, request, **kwargs):  # noqa: ARG002
        """Create a contract, with its default variant set."""

        organization = self._organization()

        request_serializer = CreateContractSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        contract = create_contract(organization, **request_serializer.validated_data)

        return Response(
            self.get_serializer(contract).data, status=status.HTTP_201_CREATED
        )

    @extend_schema(responses={200: ProvisionedContractSerializer})
    def retrieve(self, request, pk=None, **kwargs):  # noqa: ARG002
        """Return a contract."""

        return Response(self.get_serializer(self.get_object()).data)

    @extend_schema(
        request=UpdateContractSerializer,
        responses={200: ProvisionedContractSerializer},
    )
    def partial_update(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Update a contract.

        Queues the enrollment code check for a contract that uses codes, so a
        changed price, seat cap or membership type reaches its codes. A changed
        Google Sheet or tab gets the codes written out to it from scratch.
        """

        contract = self.get_object()
        sheet_before = (contract.google_sheet_target, contract.google_sheet_target_tab)
        request_serializer = UpdateContractSerializer(
            contract, data=request.data, partial=True
        )
        request_serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            contract = request_serializer.save()
            if sheet_before != (
                contract.google_sheet_target,
                contract.google_sheet_target_tab,
            ):
                clear_sheet_locations(contract)

        # The queryset prefetches contract_programs, and that cache is stale
        # once the instance has been saved, so the response would serialize
        # the programs as they were. DRF's UpdateModelMixin clears it for the
        # same reason.
        if getattr(contract, "_prefetched_objects_cache", None):
            contract._prefetched_objects_cache = {}  # noqa: SLF001

        queue_enrollment_code_check_if_required(contract)

        return Response(self.get_serializer(contract).data)

    @extend_schema(
        request=ContractProgramOrderSerializer,
        responses={200: ProvisionedContractSerializer, 400: DetailSerializer},
    )
    @action(detail=True, methods=["post"], url_path="programs/order")
    def order_programs(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Put the contract's programs in order.

        The list must name each of the contract's programs once. Add and
        remove programs with the courseware routes.
        """

        contract = self.get_object()
        request_serializer = ContractProgramOrderSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        try:
            set_contract_program_order(
                contract, request_serializer.validated_data["programs"]
            )
        except ContractProgramOrderError:
            return Response(
                {"detail": "The order must list each of the contract's programs once."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Re-read so the response has the new order, prefetched.
        return Response(
            self.get_serializer(self.get_queryset().get(pk=contract.pk)).data
        )

    @extend_schema(
        request=ContractCoursewareSerializer,
        responses={
            200: CoursewareAdditionSerializer,
            400: DetailSerializer,
            404: DetailSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def courseware(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Add a program, course or course run to the contract.

        Contract runs and their products exist when this returns. Their edX
        clones are queued, and so is the enrollment code check for a contract
        that uses codes. Repeating the call does not create another run.
        """

        contract = self.get_object()

        request_serializer = ContractCoursewareSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        courseware_id = request_serializer.validated_data["courseware_id"]

        # CourseRun.objects leaves source runs out, so without this a source
        # run's ID is a 404 that reads as if the run didn't exist.
        source_run = (
            CourseRun.all_objects.source()
            .filter(courseware_id=courseware_id)
            .select_related("course")
            .first()
        )
        if source_run:
            return Response(
                {
                    "detail": (
                        f"{courseware_id} is a source run. Contract runs are "
                        "cloned from it, so it can't be added to a contract. "
                        f"Add its course, {source_run.course.readable_id}, instead."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        courseware = self._courseware(courseware_id)

        # The 400 bodies are built from the requested ID, never the exception
        # text, which is logged instead.
        try:
            added = add_courseware_to_contract(contract, courseware)
        except SourceCourseIncompleteError:
            log.warning(
                "No source run to add %s to contract %s",
                courseware_id,
                contract.id,
                exc_info=True,
            )
            return Response(
                {"detail": f"No source run found for {courseware_id}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except InvalidKeyError:
            log.warning(
                "Invalid course key adding %s to contract %s",
                courseware_id,
                contract.id,
                exc_info=True,
            )
            return Response(
                {
                    "detail": (
                        f"Could not build a contract run key for {courseware_id}. "
                        "Check the course's readable ID."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if added.runs_added:
            queue_enrollment_code_check_if_required(contract)

        return Response(CoursewareAdditionSerializer(added).data)

    @extend_schema(
        request=RemoveContractCoursewareSerializer,
        responses={
            200: RemovedContractRunSerializer(many=True),
            404: DetailSerializer,
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="courseware/remove",
        pagination_class=None,
    )
    def remove_courseware(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Remove a program, course or course run from the contract.

        Runs are closed to new enrollments. A run with enrolled learners stays
        linked so they keep their course.
        """

        contract = self.get_object()

        request_serializer = RemoveContractCoursewareSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        courseware = self._courseware(
            request_serializer.validated_data["courseware_id"]
        )

        removed = remove_courseware_from_contract(
            contract,
            courseware,
            remove_program_runs=request_serializer.validated_data[
                "remove_program_runs"
            ],
        )

        return Response(
            RemovedContractRunSerializer(
                [
                    {"courseware_id": run.courseware_id, "unlinked": unlinked}
                    for run, unlinked in removed
                ],
                many=True,
            ).data
        )

    @extend_schema(responses={200: ContractSetupStatusSerializer})
    @action(detail=True, methods=["get"], url_path="setup-status")
    def setup_status(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Report the edX clones and enrollment codes still outstanding.

        Also lists, per variant set, which of the contract's courses have a
        run for it.
        """

        return Response(
            ContractSetupStatusSerializer(
                get_contract_setup_status(self.get_object())
            ).data
        )

    @extend_schema(request=None, responses={200: ContractSetupStatusSerializer})
    @action(detail=True, methods=["post"], url_path="retry-setup")
    def retry_setup(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Re-queue failed edX clones and the enrollment code check.

        Returns setup status as it stands after queueing.
        """

        contract = self.get_object()
        retry_contract_setup(contract)

        return Response(
            ContractSetupStatusSerializer(get_contract_setup_status(contract)).data
        )

    def _variant_set_response(self, contract, variant, response_status):
        """Return one variant set with the courses it matches."""

        coverage = next(
            entry
            for entry in get_contract_variant_coverage(contract)
            if entry["variant"].id == variant.id
        )
        return Response(
            ContractVariantSetSerializer(coverage).data, status=response_status
        )

    @extend_schema(responses={200: ContractVariantSetSerializer(many=True)})
    @action(detail=True, methods=["get"], pagination_class=None)
    def variants(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        List the contract's variant sets, default first.

        Each set lists the contract's courses that support it, whether each has
        a source run for it, and the contract's run for it if there is one.
        """

        return Response(
            ContractVariantSetSerializer(
                get_contract_variant_coverage(self.get_object()), many=True
            ).data
        )

    @extend_schema(
        request=CreateContractVariantSetSerializer,
        responses={201: ContractVariantSetSerializer, 400: DetailSerializer},
    )
    @variants.mapping.post
    def add_variant(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Add a variant set to the contract.

        Creates no runs. variants/sync creates them for the courseware already
        in the contract.
        """

        contract = self.get_object()

        request_serializer = CreateContractVariantSetSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        # The 400 bodies are fixed text, never the exception's, as for courseware.
        try:
            variant = add_contract_variant_set(
                contract, **request_serializer.validated_data, actor=request.user
            )
        except ContractVariantError:
            return Response(
                {
                    "detail": (
                        "The contract already has this variant set. If it's "
                        "inactive, turn it back on instead."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        return self._variant_set_response(contract, variant, status.HTTP_201_CREATED)

    @extend_schema(
        request=UpdateContractVariantSetSerializer,
        responses={
            200: ContractVariantSetSerializer,
            400: DetailSerializer,
            404: DetailSerializer,
        },
        parameters=[
            OpenApiParameter(
                "variant_id",
                OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description="The variant set's ID.",
            )
        ],
    )
    @action(
        detail=True,
        methods=["patch"],
        url_path=r"variants/(?P<variant_id>[0-9]+)",
        url_name="variant-detail",
    )
    def update_variant(self, request, pk=None, variant_id=None, **kwargs):  # noqa: ARG002
        """
        Turn a variant set on or off, or change its b2b_only flag.

        Turning a set off stops new runs being created for it and drops its
        runs from the contract's course list. Its existing runs and their
        enrollments are left alone. The default set can't be turned off or
        made B2B-only.
        """

        contract = self.get_object()
        variant = get_object_or_404(contract.variant_options, id=variant_id)

        request_serializer = UpdateContractVariantSetSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        try:
            update_contract_variant_set(
                contract,
                variant,
                **request_serializer.validated_data,
                actor=request.user,
            )
        except ContractVariantError:
            return Response(
                {
                    "detail": (
                        "The contract's default variant set can't be turned off "
                        "or made B2B-only."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        return self._variant_set_response(contract, variant, status.HTTP_200_OK)

    @extend_schema(request=None, responses={200: ContractVariantSyncSerializer})
    @action(detail=True, methods=["post"], url_path="variants/sync")
    def sync_variants(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Create the runs the contract's courses are missing for its variant sets.

        Run it after adding variant sets to a contract that already has
        courseware. Courses and variants that already have a run are left
        alone, so repeating the call creates nothing more. The new runs' edX
        clones are queued, and so is the enrollment code check for a contract
        that uses codes.
        """

        contract = self.get_object()
        synced = sync_contract_variants(contract)

        if synced["runs_created"]:
            queue_enrollment_code_check_if_required(contract)

        return Response(ContractVariantSyncSerializer(synced).data)

    @extend_schema(responses={200: ManagerEnrollmentCodeSerializer(many=True)})
    @action(detail=True, methods=["get"])
    def codes(self, request, pk=None, **kwargs):  # noqa: ARG002
        """List the contract's enrollment codes, with each one's latest assignment."""

        discounts = (
            self.get_object()
            .get_discounts()
            .distinct()
            .order_by("id")
            .prefetch_related(
                Prefetch(
                    "contract_redemptions",
                    queryset=DiscountContractAttachmentRedemption.objects.select_related(
                        "user"
                    ).order_by("-created_on")[:1],
                    to_attr="prefetched_redemptions",
                )
            )
        )

        return self.get_paginated_response(
            ManagerEnrollmentCodeSerializer(
                self.paginate_queryset(discounts), many=True
            ).data
        )

    @extend_schema(
        request=None, responses={200: ExpiredEnrollmentCodeSerializer(many=True)}
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="codes/expire",
        pagination_class=None,
    )
    def expire_codes(self, request, pk=None, **kwargs):  # noqa: ARG002
        """Take the contract's unused enrollment codes out of it."""

        expired = expire_unused_enrollment_codes(self.get_object())

        return Response(
            ExpiredEnrollmentCodeSerializer(
                [{"code": code, "deleted": deleted} for code, deleted in expired],
                many=True,
            ).data
        )

    @extend_schema(
        request=BulkAssignRequestSerializer,
        responses={
            200: BulkAssignResultSerializer,
            400: DetailSerializer,
            500: DetailSerializer,
        },
    )
    @action(detail=True, methods=["post"], url_path="codes/assign")
    def assign_codes(self, request, pk=None, **kwargs):  # noqa: ARG002
        """
        Assign free enrollment codes to people and email each their code.

        The same assignment as the manager dashboard's bulk assign.
        """

        contract = self.get_object()

        request_serializer = BulkAssignRequestSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        result = bulk_assign_enrollment_codes(
            contract, request_serializer.validated_data, request.user
        )
        if result is None:
            return Response(
                {"detail": "Error assigning codes."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        assignments, errors = result
        return Response(
            {
                "assigned": ManagerEnrollmentCodeSerializer(
                    [assignment.discount for assignment in assignments], many=True
                ).data,
                "errors": errors,
            }
        )


class ParseMetadataView(ProvisioningExceptionMixin, viewsets.ViewSet):
    """
    Parse IdP metadata without creating anything.

    Deliberately unnested: an operator (later, a wizard) pastes a metadata URL
    or document and sees what Keycloak makes of it before committing to a
    resource. Staff-only, and it stays that way in phase 1 - the URL form makes
    Keycloak fetch a caller-supplied address, which is an SSRF surface that
    needs an allowlist and a rate limit before it goes anywhere near a partner.
    """

    versioning_class = V0Versioning
    permission_classes = [IsAdminUser]

    @extend_schema(
        request=ParseMetadataSerializer,
        responses={
            200: inline_serializer(
                name="ParsedIdentityProviderConfigSerializer",
                fields={"config": serializers.DictField(child=serializers.CharField())},
            ),
            502: DetailSerializer,
        },
    )
    def create(self, request):
        """Return the config map Keycloak parses out of the given metadata."""

        request_serializer = ParseMetadataSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        config = parse_identity_provider_metadata(
            request_serializer.validated_data["protocol"],
            metadata_url=request_serializer.validated_data.get("metadata_url"),
            metadata_xml=request_serializer.validated_data.get("metadata_xml"),
        )

        return Response({"config": config})
