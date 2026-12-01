"""
Staff-only provisioning of per-customer Keycloak resources (capability C1).

The ownership split this implements: Pulumi keeps the realm, its authentication
flows, client scopes, clients and service-account grants; this module owns
Keycloak organizations, their domains, identity providers, IdP attribute
mappers and org<->IdP links, alongside the MITx Online records that go with
them.

Pulumi only deletes resources that are in its own state, so an organization
created here is invisible to it and safe. The cross-system hazard is alias
collision, not deletion: organization and IdP aliases are realm-wide, so an
alias created here will break a later pulumi up that declares the same name.
Every create in this module checks the realm before writing.

Keycloak has no transactions, so the ordering of each operation is what keeps
the two systems and the audit trail consistent. A create writes Keycloak first
and compensates by deleting what it made if our write fails. Everything that
changes an existing resource locks our row, reads Keycloak, writes our row and
its audit record, and writes Keycloak last, all in one atomic block: a failed
local write stops before Keycloak is touched, and a failed Keycloak write rolls
our row and the audit record back with it. The lock is what makes the state a
change is checked against, and recorded as data_before, the current one. The
window left is a commit that fails after Keycloak accepted the write.

See docs/source/b2b/provisioning_api.md.
"""

import logging
from http import HTTPStatus

from authlib.integrations.base_client.errors import OAuthError
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from mitol.common.utils import now_in_utc
from requests import ConnectionError as RequestsConnectionError
from requests import HTTPError, RequestException, Timeout

from b2b.constants import (
    IDP_ALLOWED_TRANSITIONS,
    IDP_PROTOCOL_OIDC,
    IDP_PROTOCOL_SAML,
    IDP_STATE_ACTIVE,
    IDP_STATE_DISABLED,
    IDP_STATE_DRAFT,
    IDP_STATE_KEYCLOAK_FLAGS,
    ONBOARDING_STATE_ORG_CREATED,
    PROVISIONING_ACTION_IDP_ADOPTED,
    PROVISIONING_ACTION_IDP_CREATED,
    PROVISIONING_ACTION_IDP_DELETED,
    PROVISIONING_ACTION_IDP_METADATA_REFRESHED,
    PROVISIONING_ACTION_IDP_TRANSITIONED,
    PROVISIONING_ACTION_IDP_UPDATED,
    PROVISIONING_ACTION_ONBOARDING_CHANGED,
    PROVISIONING_ACTION_ORG_CREATED,
    PROVISIONING_ACTION_ORG_UPDATED,
)
from b2b.exceptions import (
    AliasCollisionError,
    IdentityProviderNotAdoptableError,
    IdentityProviderPulumiManagedError,
    InvalidLifecycleTransitionError,
    OrganizationKeyPrefixInUseError,
    OrganizationNameCollisionError,
    OrganizationNotProvisionedError,
    OrphanedKeycloakOrganizationError,
)
from b2b.keycloak_admin_api import (
    KCAM_IDENTITY_PROVIDERS,
    KCAM_ORGANIZATIONS,
    bootstrap_client,
    get_keycloak_model,
    import_identity_provider_config,
)
from b2b.keycloak_admin_dataclasses import (
    IdentityProviderMapperRepresentation,
    IdentityProviderRepresentation,
)
from b2b.models import (
    OrganizationIdentityProvider,
    OrganizationIndexPage,
    OrganizationOnboarding,
    OrganizationPage,
    OrganizationProvisioningAudit,
)

log = logging.getLogger(__name__)

ORG_IDP_ASSOCIATION = "identity-providers"

# Keycloak's attribute-importer mapper, per protocol, and the config key each
# one reads the source attribute from. These are the same mappers
# ol-infrastructure's AttributeImporterIdentityProviderMapper resources produce,
# so an IdP built here is shaped like the ones Pulumi still declares.
IDP_ATTRIBUTE_MAPPERS = {
    IDP_PROTOCOL_SAML: "saml-user-attribute-idp-mapper",
    IDP_PROTOCOL_OIDC: "oidc-user-attribute-idp-mapper",
}


def _audit(  # noqa: PLR0913
    organization,
    action,
    *,
    actor,
    identity_provider_alias="",
    data_before=None,
    data_after=None,
):
    """
    Record a provisioning change.

    Called by every function below that changes something, after the change
    has happened, so the audit trail covers any caller and not only the API.
    """

    OrganizationProvisioningAudit.objects.create(
        organization=organization,
        org_key=organization.org_key,
        action=action,
        acting_user=actor,
        identity_provider_alias=identity_provider_alias,
        data_before=data_before,
        data_after=data_after,
    )


def _locked(instance):
    """
    Re-read a row under a lock that is held until the transaction ends.

    The caller's instance may be stale, and two concurrent changes to the same
    row would otherwise both check and audit against the same starting state.
    Must be called inside transaction.atomic().
    """

    return type(instance).objects.select_for_update().get(pk=instance.pk)


def _refuse_pulumi_managed(identity_provider):
    """
    Refuse to change an IdP that Pulumi still declares.

    Raises:
    - IdentityProviderPulumiManagedError: the IdP is pulumi_managed
    """

    if identity_provider.pulumi_managed:
        msg = (
            f"The identity provider '{identity_provider.alias}' is still "
            "managed by Pulumi in ol-infrastructure. Change it there until "
            "it has been moved out of Pulumi and released."
        )
        raise IdentityProviderPulumiManagedError(msg)


def _locked_unmanaged(identity_provider):
    """
    Lock an IdP row, refusing one that Pulumi still declares.

    Must be called inside transaction.atomic(). Checked under the lock so a
    release or adoption racing the change can't slip past it.
    """

    identity_provider = _locked(identity_provider)
    _refuse_pulumi_managed(identity_provider)
    return identity_provider


def _onboarding_snapshot(onboarding):
    """Return the audited fields of an onboarding record."""

    if onboarding is None:
        return None
    return {"state": onboarding.state, "notes": onboarding.notes}


class KeycloakConnection:
    """
    A Keycloak admin client and the models built on it.

    Bootstrapping the client fetches OIDC discovery and a token, so the
    provisioning calls share one rather than each making their own.
    """

    def __init__(self, client=None):
        self.client = client or bootstrap_client()
        self.organizations = get_keycloak_model(*KCAM_ORGANIZATIONS, client=self.client)
        self.identity_providers = get_keycloak_model(
            *KCAM_IDENTITY_PROVIDERS, client=self.client
        )


def realm_organization_aliases(connection):
    """
    Return every organization alias in the realm, lowercased.

    Includes the organizations Pulumi still owns - that is the point.

    Args:
    - connection (KeycloakConnection): the Keycloak connection to use.
    Returns:
    - set[str]: the aliases in use.
    """

    return {
        org.alias.lower()
        for org in connection.organizations.list_all()
        if org.alias is not None
    }


def realm_identity_provider_aliases(connection):
    """
    Return every identity provider alias in the realm, lowercased.

    Args:
    - connection (KeycloakConnection): the Keycloak connection to use.
    Returns:
    - set[str]: the aliases in use.
    """

    return {
        idp.alias.lower()
        for idp in connection.identity_providers.list_all()
        if idp.alias is not None
    }


def _require_provisioned(organization):
    """
    Refuse to act on an organization that has no Keycloak counterpart.

    Without this the admin call goes to organizations/None, Keycloak answers
    404, and the operator is told the Keycloak API failed - a 502 they would
    retry forever. Keycloak is fine; our record is the incomplete one.

    Args:
    - organization (OrganizationPage): the organization to check.
    Raises:
    - OrganizationNotProvisionedError: it has no sso_organization_id.
    """

    if not organization.sso_organization_id:
        msg = (
            f"Organization '{organization.org_key}' has no Keycloak "
            "organization. It predates this API and needs backfilling before "
            "it can be managed here."
        )
        raise OrganizationNotProvisionedError(msg)


def _find_organization_by_alias(connection, alias):
    """Return the realm's organization with this alias, or None."""

    return next(
        (
            org
            for org in connection.organizations.list_all()
            if org.alias is not None and org.alias.lower() == alias.lower()
        ),
        None,
    )


def create_organization(  # noqa: PLR0913
    *,
    name,
    org_key,
    org_key_prefix=None,
    domains=(),
    description="",
    redirect_url="",
    connection=None,
    actor=None,
):
    """
    Create a Keycloak organization and the MITx Online records beside it.

    The ordering is what makes this safe. Keycloak has no transactions, so the
    Keycloak write goes first - it is the step most likely to fail for reasons
    outside our control - and the MITx Online writes go into one atomic block
    afterwards. A failure there is compensated by deleting the Keycloak
    organization we just made, because a Keycloak org with no MITx Online
    counterpart is exactly the orphan shape this exists to prevent.

    The Keycloak alias is the org_key verbatim. That is not cosmetic:
    reconcile_single_keycloak_org derives org_key from the alias when it adopts
    an organization, so any other choice would give an adopted org a different
    org_key from the one it was created with - and org_key is baked into every
    B2B courseware ID.

    Args:
    - name (str): the organization's display name
    - org_key (str): the immutable short key, used as the Keycloak alias
    - org_key_prefix (str): courseware ID prefix; defaults to the model default
    - domains (list[str]): email domains to assert for the organization
    - description (str): free-form description
    - redirect_url (str): where Keycloak sends members after login
    - connection (KeycloakConnection): an existing connection, if any
    - actor (User): who asked for this, for the audit trail
    Returns:
    - OrganizationPage: the new organization
    Raises:
    - AliasCollisionError: org_key is taken here or in the realm
    - OrganizationNameCollisionError: the name's page slug is already taken
    - OrphanedKeycloakOrganizationError: the MITx Online write and its
      compensating delete both failed
    - requests.HTTPError: Keycloak rejected the create
    """

    connection = connection or KeycloakConnection()

    if OrganizationPage.objects.filter(org_key=org_key).exists():
        msg = f"An organization with org key '{org_key}' already exists."
        raise AliasCollisionError(msg)

    if org_key.lower() in realm_organization_aliases(connection):
        msg = (
            f"The alias '{org_key}' is already in use by an organization in the "
            "Keycloak realm."
        )
        raise AliasCollisionError(msg)

    # Resolve the parent page here rather than inside the transaction below. It
    # is a precondition we can check before touching Keycloak, and a
    # precondition checked after the irreversible external write is one the
    # compensation has to clean up for no reason.
    organization_index = OrganizationIndexPage.objects.first()
    if organization_index is None:
        msg = (
            "No OrganizationIndexPage exists; the CMS is not set up to hold "
            "organizations."
        )
        raise ImproperlyConfigured(msg)

    # add_child() enforces sibling slug uniqueness with a ValidationError, after
    # the Keycloak write. Checking here keeps a duplicate name from creating and
    # then compensating a Keycloak organization, and gives the caller a 409.
    if (
        organization_index.get_children()
        .filter(slug=OrganizationPage.slug_for_name(name))
        .exists()
    ):
        msg = (
            f"An organization named '{name}', or one whose name produces the same "
            "page slug, already exists."
        )
        raise OrganizationNameCollisionError(msg)

    # Domains are written verified, with no verification having occurred: staff
    # are asserting them. That is defensible only while the asserting party is
    # MIT staff, and stops being so the moment the partner-facing wizard (C2)
    # lets a customer assert their own domain.
    keycloak_payload = {
        "name": name,
        "alias": org_key,
        "enabled": True,
        "description": description,
        "redirectUrl": redirect_url,
        "domains": [{"name": domain, "verified": True} for domain in domains],
    }

    sso_organization_id = connection.organizations.create(keycloak_payload)

    if not sso_organization_id:
        # Keycloak answers the create with 201 and an empty body, so the ID
        # normally comes from the Location header. Fall back to looking the
        # organization up by the alias we just claimed.
        created = _find_organization_by_alias(connection, org_key)
        sso_organization_id = created.id if created else None

    if not sso_organization_id:
        # Keycloak accepted the create but we cannot find what it made. Writing
        # our row anyway would produce an OrganizationPage with a null
        # sso_organization_id, which is the silently-broken shape this saga
        # exists to prevent - attach_user() would no-op for every member. We
        # cannot compensate either, because the delete needs the ID we do not
        # have. Leave it for reconcile_keycloak_orgs to adopt by alias.
        log.error(
            "Created a Keycloak organization with alias %s but could not "
            "resolve its ID, from the Location header or by lookup",
            org_key,
        )
        msg = (
            f"Keycloak accepted the organization '{org_key}' but did not "
            "report its ID, so no MITx Online record could be written."
        )
        raise OrphanedKeycloakOrganizationError(msg)

    try:
        with transaction.atomic():
            organization = OrganizationPage(
                name=name,
                org_key=org_key,
                description=description,
                sso_organization_id=sso_organization_id,
            )
            if org_key_prefix:
                organization.org_key_prefix = org_key_prefix

            organization_index.add_child(instance=organization)
            organization.save()

            OrganizationOnboarding.objects.create(
                organization=organization,
                state=ONBOARDING_STATE_ORG_CREATED,
                state_changed_at=now_in_utc(),
            )

            _audit(
                organization,
                PROVISIONING_ACTION_ORG_CREATED,
                actor=actor,
                data_after={
                    "name": name,
                    "org_key": org_key,
                    "org_key_prefix": organization.org_key_prefix,
                    "description": description,
                    "redirect_url": redirect_url,
                    "domains": list(domains),
                    "sso_organization_id": str(sso_organization_id),
                },
            )
    except Exception as write_error:
        try:
            connection.organizations.delete(sso_organization_id)
        except Exception as compensation_error:
            # Both writes failed. Do not retry against a system that just
            # failed - log the orphan loudly and let reconcile_keycloak_orgs
            # adopt it on its next run, which is the correct outcome anyway.
            log.error(  # noqa: TRY400
                "Orphaned Keycloak organization %s (alias %s): the MITx Online "
                "write failed and the compensating delete failed too",
                sso_organization_id,
                org_key,
            )
            msg = (
                f"Keycloak organization {sso_organization_id} was created but "
                "MITx Online records could not be written and the organization "
                "could not be removed."
            )
            raise OrphanedKeycloakOrganizationError(msg) from compensation_error
        raise write_error  # noqa: TRY201

    return organization


def link_organization_to_keycloak(organization, *, connection=None, actor=None):
    """
    Give an organization that predates the provisioning API a Keycloak org.

    An existing realm organization with the same alias is adopted rather than
    duplicated, because aliases are realm-wide and reconcile_keycloak_orgs
    would otherwise find two candidates for one org_key. Otherwise one is
    created with the org_key as its alias, matching create_organization.

    Args:
    - organization (OrganizationPage): an organization with no sso_organization_id
    - connection (KeycloakConnection): an existing connection, if any
    - actor (User): who asked for this, for the audit trail
    Returns:
    - tuple(bool, list[User]): True if a Keycloak organization was created,
      False if one was adopted; and the members who could not be added to it
    Raises:
    - ValueError: the organization already has a Keycloak organization
    - AliasCollisionError: the realm organization with this alias is already
      linked to another organization here
    - OrphanedKeycloakOrganizationError: Keycloak accepted the create but the ID
      could not be resolved
    - requests.HTTPError: Keycloak rejected the create

    If the local write fails after a create, the Keycloak organization is left
    in place and the next call adopts it by alias.

    Existing members are marked keep_until_seen before the link is saved.
    reconcile_user_orgs removes a user from any linked org missing from their
    token, and a freshly linked org is in nobody's token until they are added
    to it in Keycloak and their session refreshes. The members are then pushed
    into Keycloak; one who can't be (no global_id, or an HTTP error) keeps
    access through the flag and is logged.
    """

    if organization.sso_organization_id:
        msg = f"Organization '{organization.org_key}' is already linked to Keycloak."
        raise ValueError(msg)

    connection = connection or KeycloakConnection()

    keycloak_org = _find_organization_by_alias(connection, organization.org_key)
    created = keycloak_org is None

    if created:
        sso_organization_id = connection.organizations.create(
            {
                "name": organization.name,
                "alias": organization.org_key,
                "enabled": True,
                "description": organization.description,
            }
        )
        if not sso_organization_id:
            keycloak_org = _find_organization_by_alias(connection, organization.org_key)
            sso_organization_id = keycloak_org.id if keycloak_org else None
        if not sso_organization_id:
            log.error(
                "Created a Keycloak organization with alias %s but could not "
                "resolve its ID",
                organization.org_key,
            )
            msg = (
                f"Keycloak accepted the organization '{organization.org_key}' but "
                "did not report its ID."
            )
            raise OrphanedKeycloakOrganizationError(msg)
    else:
        sso_organization_id = keycloak_org.id
        if OrganizationPage.objects.filter(
            sso_organization_id=sso_organization_id
        ).exists():
            msg = (
                f"The Keycloak organization with alias '{keycloak_org.alias}' is "
                "already linked to another organization here."
            )
            raise AliasCollisionError(msg)

    with transaction.atomic():
        organization.organization_users.update(
            keep_until_seen=True, added_to_keycloak_at=None
        )
        organization.sso_organization_id = sso_organization_id
        organization.save(audit_sso_link=False)
        OrganizationOnboarding.objects.get_or_create(
            organization=organization,
            defaults={
                "state": ONBOARDING_STATE_ORG_CREATED,
                "state_changed_at": now_in_utc(),
            },
        )
        _audit(
            organization,
            PROVISIONING_ACTION_ORG_UPDATED,
            actor=actor,
            data_before={"sso_organization_id": None},
            data_after={
                "sso_organization_id": str(sso_organization_id),
                "keycloak_organization": "created" if created else "adopted",
            },
        )

    failed_members = sync_organization_members_to_keycloak(
        organization, connection=connection
    )

    return created, failed_members


def _is_keycloak_outage(exc):
    """Whether a failed write means Keycloak is unavailable, not that it refused one member."""

    if isinstance(exc, HTTPError):
        return (
            exc.response is not None
            and exc.response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
        )
    return isinstance(exc, (RequestsConnectionError, Timeout, OAuthError))


def sync_organization_members_to_keycloak(
    organization, *, connection, stop_on_outage=False
):
    """
    Add the organization's unconfirmed members to its Keycloak organization.

    Only keep_until_seen members with no added_to_keycloak_at are pushed: the
    ones MITx Online added itself and has not yet got into Keycloak. A member
    without the flag was last confirmed by a token, and one with the timestamp
    was accepted by Keycloak, so if Keycloak no longer has either they were
    removed there, and pushing them would undo the removal.

    Args:
    - organization (OrganizationPage): a linked organization
    - connection (KeycloakConnection): the Keycloak connection to use
    - stop_on_outage (bool): re-raise a connection error, timeout, 5xx or
      token failure instead of trying the next member, each of whom would
      wait out the same request timeout
    Returns:
    - list[User]: the members who could not be added
    """

    failed = []
    for user_org in organization.organization_users.filter(
        keep_until_seen=True, added_to_keycloak_at__isnull=True
    ).select_related("user"):
        user = user_org.user
        if not user.global_id:
            log.warning(
                "Cannot add %s to Keycloak organization %s: no global_id",
                user,
                organization.org_key,
            )
            failed.append(user)
            continue
        try:
            connection.organizations.associate(
                "members", organization.sso_organization_id, user.global_id
            )
        except (RequestException, OAuthError) as exc:
            if stop_on_outage and _is_keycloak_outage(exc):
                raise
            # An adopted realm org may already have this member.
            already_member = (
                isinstance(exc, HTTPError)
                and exc.response is not None
                and exc.response.status_code == HTTPStatus.CONFLICT
            )
            if not already_member:
                log.exception(
                    "Could not add %s to Keycloak organization %s",
                    user,
                    organization.org_key,
                )
                failed.append(user)
                continue
        # An update, not a save: the membership may have been removed since
        # the loop started, and saving a deleted row raises.
        organization.organization_users.filter(pk=user_org.pk).update(
            added_to_keycloak_at=now_in_utc()
        )

    return failed


def push_unconfirmed_members_to_keycloak(connection=None):
    """
    Retry the Keycloak membership write for every unconfirmed member.

    process_add_org_membership writes Keycloak once, when the membership is
    created, and carries on if Keycloak answers with an HTTP error. Nothing
    else retries it, so the member keeps access through keep_until_seen and
    Keycloak never learns about them. This pushes those members again, along
    with any whose row already existed. Each member is pushed until Keycloak
    accepts them and no further, so removing them in Keycloak afterwards
    sticks. The flag clears as usual, in reconcile_user_orgs, once the
    organization shows up in the member's token.

    If Keycloak is unavailable the run stops there, raising, and the next
    scheduled run carries on from whoever is still unconfirmed.

    Args:
    - connection (KeycloakConnection): an existing connection, if any
    Returns:
    - dict[str, list[User]]: the members who could not be added, by org_key
    """

    organizations = OrganizationPage.objects.filter(
        sso_organization_id__isnull=False,
        organization_users__keep_until_seen=True,
        organization_users__added_to_keycloak_at__isnull=True,
    ).distinct()

    failed = {}
    for organization in organizations:
        connection = connection or KeycloakConnection()
        failed_members = sync_organization_members_to_keycloak(
            organization, connection=connection, stop_on_outage=True
        )
        if failed_members:
            failed[organization.org_key] = failed_members
            log.warning(
                "Could not add %s member(s) of %s to its Keycloak organization: %s",
                len(failed_members),
                organization.org_key,
                [user.id for user in failed_members],
            )

    return failed


def update_organization(  # noqa: PLR0913
    organization,
    *,
    name=None,
    description=None,
    redirect_url=None,
    domains=None,
    org_key_prefix=None,
    connection=None,
    actor=None,
):
    """
    Update an organization in both systems.

    org_key is deliberately not updatable: it is in every B2B courseware ID via
    create_contract_run_key, which is also why reconcile_single_keycloak_org
    refuses to change it on adoption, and it is the Keycloak organization's
    alias, which Keycloak does not let change.

    org_key_prefix is in every courseware ID too, but only in MITx Online, so
    it can change until the organization has a contract run.

    Keycloak's organization PUT replaces rather than merges, so this reads the
    current representation and writes it back with the changes applied.

    Args:
    - organization (OrganizationPage): the organization to update
    - name (str): new display name, if changing
    - description (str): new description, if changing
    - redirect_url (str): new post-login redirect, if changing
    - domains (list[str]): the complete new domain list, if changing
    - org_key_prefix (str): new courseware ID prefix, if changing; "" for none
    - connection (KeycloakConnection): an existing connection, if any
    - actor (User): who asked for this, for the audit trail
    Returns:
    - OrganizationPage: the updated organization
    Raises:
    - OrganizationNotProvisionedError: the organization has no Keycloak record
    - OrganizationKeyPrefixInUseError: org_key_prefix changes after a contract run
    """

    connection = connection or KeycloakConnection()

    with transaction.atomic():
        organization = _locked(organization)
        _require_provisioned(organization)

        keycloak_org = connection.organizations.get(organization.sso_organization_id)
        payload = keycloak_org.model_dump(by_alias=True, exclude_none=True)

        current = {
            "name": organization.name,
            "description": organization.description,
            "redirect_url": keycloak_org.redirect_url,
            "domains": [domain.name for domain in keycloak_org.domains or []],
            "org_key_prefix": organization.org_key_prefix,
        }
        requested = {
            "name": name,
            "description": description,
            "redirect_url": redirect_url,
            "domains": list(domains) if domains is not None else None,
            "org_key_prefix": org_key_prefix,
        }
        changed = {
            field: value
            for field, value in requested.items()
            if value is not None and value != current[field]
        }

        if "org_key_prefix" in changed:
            if organization.contract_runs_exist():
                msg = (
                    f"The courseware ID prefix of '{organization.org_key}' can't "
                    "change: course runs have already been created for its "
                    "contracts, and their IDs carry the current prefix."
                )
                raise OrganizationKeyPrefixInUseError(msg)
            organization.org_key_prefix = org_key_prefix

        if name is not None:
            payload["name"] = name
            organization.name = name
        if description is not None:
            payload["description"] = description
            organization.description = description
        if redirect_url is not None:
            payload["redirectUrl"] = redirect_url
        if domains is not None:
            payload["domains"] = [
                {"name": domain, "verified": True} for domain in domains
            ]

        organization.save()
        if changed:
            _audit(
                organization,
                PROVISIONING_ACTION_ORG_UPDATED,
                actor=actor,
                data_before={field: current[field] for field in changed},
                data_after=changed,
            )

        connection.organizations.update(organization.sso_organization_id, payload)

    return organization


def set_organization_logo(organization, logo, *, actor=None):
    """
    Replace or clear an organization's logo.

    The logo exists only in MITx Online, so unlike update_organization this
    needs no Keycloak record. The replaced file stays in storage: Wagtail
    revisions saved before this change still name it.

    Args:
    - organization (OrganizationPage): the organization
    - logo (UploadedFile | None): the new logo, or None to clear it
    - actor (User): who asked for this, for the audit trail
    Returns:
    - OrganizationPage: the updated organization
    """

    with transaction.atomic():
        organization = _locked(organization)
        before = organization.logo.name or None

        if logo is None and before is None:
            return organization

        organization.logo = logo
        organization.save()

        _audit(
            organization,
            PROVISIONING_ACTION_ORG_UPDATED,
            actor=actor,
            data_before={"logo": before},
            data_after={"logo": organization.logo.name or None},
        )

    return organization


def set_onboarding_state(organization, state, *, notes=None, actor=None):
    """
    Record where an organization is in the onboarding sequence.

    Descriptive only: nothing gates on the state.

    Args:
    - organization (OrganizationPage): the organization
    - state (str): the onboarding state to record
    - notes (str): replacement notes, if any
    - actor (User): who recorded it, for the audit trail
    Returns:
    - OrganizationOnboarding: the updated record
    """

    with transaction.atomic():
        onboarding = OrganizationOnboarding.objects.filter(
            organization=organization
        ).first()
        before = _onboarding_snapshot(onboarding)
        onboarding = onboarding or OrganizationOnboarding(organization=organization)
        onboarding.set_state(state, notes=notes)

        _audit(
            organization,
            PROVISIONING_ACTION_ONBOARDING_CHANGED,
            actor=actor,
            data_before=before,
            data_after=_onboarding_snapshot(onboarding),
        )

    return onboarding


def parse_identity_provider_metadata(
    protocol, *, metadata_url=None, metadata_xml=None, connection=None
):
    """
    Parse IdP metadata without creating anything.

    Keycloak does the parsing. This is the cheapest useful call in the API and
    the one the eventual wizard leans on hardest: paste a metadata URL, see what
    Keycloak makes of it, before committing to a resource.

    It is also the endpoint most likely to be abused as an SSRF probe, since the
    URL form makes Keycloak fetch a caller-supplied address and that egress is
    confirmed working. Keep it staff-only.

    Args:
    - protocol (str): "saml" or "oidc"
    - metadata_url (str): a metadata or discovery URL for Keycloak to fetch
    - metadata_xml (str): the metadata document, uploaded instead of fetched
    - connection (KeycloakConnection): an existing connection, if any
    Returns:
    - dict: the config map Keycloak parsed out of the metadata
    """

    connection = connection or KeycloakConnection()

    return import_identity_provider_config(
        protocol,
        from_url=metadata_url,
        metadata=metadata_xml,
        client=connection.client,
    )


def _attribute_mapper_source_key(protocol, *, friendly):
    """Return the mapper config key that holds the source attribute or claim."""

    if protocol == IDP_PROTOCOL_OIDC:
        return "claim"
    return "attribute.friendly.name" if friendly else "attribute.name"


def _attribute_mapper_payload(protocol, alias, user_attribute, source, *, friendly):
    """Build one attribute-importer mapper representation."""

    source_key = _attribute_mapper_source_key(protocol, friendly=friendly)
    if protocol == IDP_PROTOCOL_SAML:
        config = {
            source_key: source,
            "user.attribute": user_attribute,
            "syncMode": "INHERIT",
            "attribute.name.format": "ATTRIBUTE_FORMAT_URI",
        }
    else:
        config = {
            source_key: source,
            "user.attribute": user_attribute,
            "syncMode": "INHERIT",
        }

    return {
        "name": f"{alias}-{user_attribute}-mapper",
        "identityProviderAlias": alias,
        "identityProviderMapper": IDP_ATTRIBUTE_MAPPERS[protocol],
        "config": config,
    }


def _create_attribute_mappers(
    connection, alias, protocol, attribute_map, attribute_name_map
):
    """Create the IdP's attribute-importer mappers in Keycloak."""

    for user_attribute, source in (attribute_map or {}).items():
        connection.client.create_returning_id(
            f"identity-provider/instances/{alias}/mappers",
            _attribute_mapper_payload(
                protocol, alias, user_attribute, source, friendly=True
            ),
        )

    for user_attribute, source in (attribute_name_map or {}).items():
        connection.client.create_returning_id(
            f"identity-provider/instances/{alias}/mappers",
            _attribute_mapper_payload(
                protocol, alias, user_attribute, source, friendly=False
            ),
        )


def _attribute_importer_mappers(connection, alias):
    """
    Return the IdP's attribute-importer mappers.

    Only the attribute importers are ever edited. A mapper of another type - a
    username template, a hardcoded role - was added out of band and has nothing
    to do with the maps being supplied, so an attribute edit does not destroy
    it.
    """

    existing = connection.client.list(
        f"identity-provider/instances/{alias}/mappers",
        IdentityProviderMapperRepresentation,
    )
    return [
        mapper
        for mapper in existing
        if mapper.identity_provider_mapper in IDP_ATTRIBUTE_MAPPERS.values()
    ]


def _read_attribute_mapper(protocol, mapper):
    """
    Return (user_attribute, friendly, source) for an attribute-importer mapper.

    `friendly` says which map the mapping belongs in: attribute_map (a SAML
    FriendlyName, or any OIDC claim) or attribute_name_map (a SAML Name). A
    SAML mapper carrying both a FriendlyName and a Name is read by its
    FriendlyName. Nothing here or in ol-infrastructure creates one.

    A mapper with no user attribute or no source imports nothing, so it is
    None. One edited into that state in the Keycloak console must not stop
    the rest from being read.
    """

    config = mapper.config or {}
    if protocol == IDP_PROTOCOL_OIDC:
        friendly, source = True, config.get("claim")
    elif config.get("attribute.friendly.name"):
        friendly, source = True, config["attribute.friendly.name"]
    else:
        friendly, source = False, config.get("attribute.name")
    user_attribute = config.get("user.attribute")
    if not (user_attribute and source):
        return None
    return user_attribute, friendly, source


def _reported_attribute_mappers(protocol, existing):
    """
    Map (user_attribute, friendly) to the mapper a read reports for it, and
    its source.

    The maps hold one source per user attribute, so when two mappers import
    the same one, the later is reported.
    """

    reported = {}
    for mapper in existing:
        mapping = _read_attribute_mapper(protocol, mapper)
        if mapping is not None:
            user_attribute, friendly, source = mapping
            reported[(user_attribute, friendly)] = (mapper, source)
    return reported


def get_identity_provider_attribute_maps(identity_provider, *, connection=None):
    """
    Return the IdP's attribute mappers as the two maps an update takes.

    The maps are the whole mapper set on an update, so a caller editing one
    mapping has to start from what Keycloak holds now. Keycloak is the only
    place the mappers are stored. See _read_attribute_mapper for how a mapper
    is read.

    Args:
    - identity_provider (OrganizationIdentityProvider): the IdP to read
    - connection (KeycloakConnection): the Keycloak connection to use
    Returns:
    - tuple of (attribute_map, attribute_name_map)
    """

    connection = connection or KeycloakConnection()
    maps = {True: {}, False: {}}

    for (user_attribute, friendly), (_, source) in _reported_attribute_mappers(
        identity_provider.protocol,
        _attribute_importer_mappers(connection, identity_provider.alias),
    ).items():
        maps[friendly][user_attribute] = source

    return maps[True], maps[False]


def _update_attribute_mappers(  # noqa: PLR0913
    connection, alias, protocol, existing, attribute_map, attribute_name_map
):
    """
    Bring the IdP's attribute-importer mappers in line with the supplied maps.

    The two maps together are the whole mapper set, the way `domains` is the
    whole domain list on an organization update, and each entry is matched to
    the mapper get_identity_provider_attribute_maps reported for it:
    - an unchanged mapping leaves its mapper alone
    - a changed source is written to the existing mapper, keeping the rest of
      its config (sync mode, SAML name format) and its name, which may have
      been set outside this API, e.g. by ol-infrastructure
    - a mapping no longer in the maps deletes its mapper
    - a new mapping gets a mapper with _attribute_mapper_payload's defaults

    A mapper the read did not report is left alone, because the maps cannot
    say anything about it: the earlier of two mappers importing the same user
    attribute, and a mapper with no user attribute or no source. Deleting
    them would lose a mapping nobody chose to remove.

    Deletes and updates run before creates, so moving a SAML attribute
    between the two maps frees the `{alias}-{attribute}-mapper` name before
    the new mapper takes it.

    Args:
    - connection (KeycloakConnection): the Keycloak connection to use
    - alias (str): the IdP alias
    - protocol (str): "saml" or "oidc"
    - existing (list): the IdP's mappers, from _attribute_importer_mappers
    - attribute_map (dict): user attribute -> SAML friendly name / OIDC claim
    - attribute_name_map (dict): user attribute -> SAML attribute name
    """

    endpoint = f"identity-provider/instances/{alias}/mappers"
    wanted = {
        **{
            (user_attribute, True): source
            for user_attribute, source in (attribute_map or {}).items()
        },
        **{
            (user_attribute, False): source
            for user_attribute, source in (attribute_name_map or {}).items()
        },
    }
    reported = _reported_attribute_mappers(protocol, existing)

    for (user_attribute, friendly), (mapper, source) in reported.items():
        if (user_attribute, friendly) not in wanted:
            connection.client.delete(f"{endpoint}/{mapper.id}")
            continue
        wanted_source = wanted[(user_attribute, friendly)]
        if wanted_source != source:
            source_key = _attribute_mapper_source_key(protocol, friendly=friendly)
            updated = mapper.model_copy(
                update={"config": {**mapper.config, source_key: wanted_source}}
            )
            connection.client.save(
                f"{endpoint}/{mapper.id}",
                updated.model_dump(by_alias=True, exclude_none=True),
            )

    for (user_attribute, friendly), source in wanted.items():
        if (user_attribute, friendly) not in reported:
            connection.client.create_returning_id(
                endpoint,
                _attribute_mapper_payload(
                    protocol, alias, user_attribute, source, friendly=friendly
                ),
            )


def create_identity_provider(  # noqa: PLR0913
    organization,
    *,
    alias,
    protocol,
    display_name="",
    metadata_url=None,
    metadata_xml=None,
    client_id=None,
    client_secret=None,
    attribute_map=None,
    attribute_name_map=None,
    connection=None,
    actor=None,
):
    """
    Create an identity provider for an organization and link the two.

    The IdP starts in `draft`, which is disabled in Keycloak. Nobody can reach
    it until somebody transitions it to `testing`.

    Same ordering rule as the organization saga: Keycloak first, our row last,
    compensating delete if our row cannot be written.

    Args:
    - organization (OrganizationPage): the organization to attach the IdP to
    - alias (str): the realm-wide IdP alias
    - protocol (str): "saml" or "oidc"
    - display_name (str): the IdP's display name
    - metadata_url (str): SAML metadata or OIDC discovery URL
    - metadata_xml (str): SAML metadata document, instead of a URL
    - client_id (str): OIDC client ID
    - client_secret (str): OIDC client secret
    - attribute_map (dict): user attribute -> SAML friendly name / OIDC claim
    - attribute_name_map (dict): user attribute -> SAML attribute name
    - connection (KeycloakConnection): an existing connection, if any
    - actor (User): who asked for this, for the audit trail
    Returns:
    - OrganizationIdentityProvider: the new record
    Raises:
    - AliasCollisionError: the alias is taken here or in the realm
    - OrganizationNotProvisionedError: the organization has no Keycloak record
    """

    # Before anything is written. Without it the IdP is created in Keycloak and
    # only the org<->IdP link fails, so the compensation deletes an IdP we
    # should never have made - a wasted round trip reported as 502.
    _require_provisioned(organization)

    connection = connection or KeycloakConnection()

    if OrganizationIdentityProvider.objects.filter(alias=alias).exists():
        msg = f"An identity provider with alias '{alias}' already exists."
        raise AliasCollisionError(msg)

    if alias.lower() in realm_identity_provider_aliases(connection):
        msg = (
            f"The alias '{alias}' is already in use by an identity provider in "
            "the Keycloak realm."
        )
        raise AliasCollisionError(msg)

    # The artifact is what Keycloak parsed out of the partner's metadata, and
    # nothing else: the OIDC client secret we add below goes to Keycloak but is
    # never persisted here, because this field is served back over the API.
    metadata_artifact = parse_identity_provider_metadata(
        protocol,
        metadata_url=metadata_url,
        metadata_xml=metadata_xml,
        connection=connection,
    )
    fetched_at = now_in_utc()

    config = dict(metadata_artifact)
    if protocol == IDP_PROTOCOL_OIDC:
        config.update({"clientId": client_id, "clientSecret": client_secret})
    elif metadata_url:
        # Let Keycloak re-read the descriptor itself, matching what the Pulumi
        # SAML resources set.
        config.update(
            {
                "metadataDescriptorUrl": metadata_url,
                "useMetadataDescriptorUrl": "true",
            }
        )

    draft_flags = IDP_STATE_KEYCLOAK_FLAGS[IDP_STATE_DRAFT]
    internal_id = connection.identity_providers.create(
        {
            "alias": alias,
            "displayName": display_name,
            "providerId": protocol,
            "enabled": draft_flags["enabled"],
            "hideOnLogin": draft_flags["hideOnLogin"],
            "config": config,
        }
    )

    try:
        _create_attribute_mappers(
            connection, alias, protocol, attribute_map, attribute_name_map
        )
        connection.organizations.associate(
            ORG_IDP_ASSOCIATION, organization.sso_organization_id, alias
        )
        with transaction.atomic():
            identity_provider = OrganizationIdentityProvider.objects.create(
                organization=organization,
                alias=alias,
                protocol=protocol,
                display_name=display_name,
                internal_id=internal_id or "",
                metadata_source=metadata_url or metadata_xml or "",
                metadata_artifact=metadata_artifact,
                metadata_fetched_at=fetched_at,
            )
            # The client secret is left out on purpose: it went to Keycloak
            # and is not stored anywhere on our side, this included.
            _audit(
                organization,
                PROVISIONING_ACTION_IDP_CREATED,
                actor=actor,
                identity_provider_alias=alias,
                data_after={
                    "protocol": protocol,
                    "display_name": display_name,
                    "lifecycle_state": identity_provider.lifecycle_state,
                    "metadata_url": metadata_url or None,
                    "metadata_xml_uploaded": bool(metadata_xml),
                    "client_id": client_id or None,
                    "attribute_map": attribute_map or {},
                    "attribute_name_map": attribute_name_map or {},
                },
            )
    except Exception:
        connection.identity_providers.delete(alias)
        raise

    return identity_provider


def _adopted_metadata_source(keycloak_idp):
    """
    Return the metadata URL to record for an IdP created outside this API.

    ol-infrastructure configures a SAML IdP from its metadata URL as
    metadataDescriptorUrl, and keeps only the issuer from an OIDC IdP's
    discovery document. The discovery document is at a fixed path under the
    issuer (OpenID Connect Discovery 1.0, section 4).

    Args:
    - keycloak_idp (IdentityProviderRepresentation): the IdP as Keycloak has it
    Returns:
    - str: the URL, or None when Keycloak holds nothing to refresh from
    """

    config = keycloak_idp.config or {}

    if keycloak_idp.provider_id == IDP_PROTOCOL_SAML:
        return config.get("metadataDescriptorUrl") or None

    issuer = config.get("issuer")
    if keycloak_idp.provider_id == IDP_PROTOCOL_OIDC and issuer:
        return f"{issuer.rstrip('/')}/.well-known/openid-configuration"

    return None


def adoption_metadata_source(keycloak_idp, metadata_source=None):
    """
    Return the metadata source adopt_identity_provider would record.

    Separate so a dry run can tell which IdPs a real run would skip.

    Args:
    - keycloak_idp (IdentityProviderRepresentation): the IdP as Keycloak has it
    - metadata_source (str): a source supplied by the caller, if any
    Returns:
    - str: the supplied source, or one derived from Keycloak's config
    Raises:
    - IdentityProviderNotAdoptableError: it isn't SAML or OIDC, or no source
      was supplied and Keycloak holds no metadata URL or issuer for it
    """

    if keycloak_idp.provider_id not in (IDP_PROTOCOL_SAML, IDP_PROTOCOL_OIDC):
        msg = (
            f"The identity provider '{keycloak_idp.alias}' is a "
            f"{keycloak_idp.provider_id} provider, not SAML or OIDC."
        )
        raise IdentityProviderNotAdoptableError(msg)

    metadata_source = metadata_source or _adopted_metadata_source(keycloak_idp)
    if metadata_source is None:
        msg = (
            f"The identity provider '{keycloak_idp.alias}' "
            f"({keycloak_idp.provider_id}) has no metadata URL or issuer in "
            "Keycloak to record as its metadata source. Pass one with --source."
        )
        raise IdentityProviderNotAdoptableError(msg)

    return metadata_source


def organization_identity_providers(connection, organization):
    """
    Return the IdPs Keycloak links to an organization.

    Read from organizations/{id}/identity-providers, the association
    create_identity_provider writes, so this doesn't depend on which link
    field Keycloak's IdP representation carries (organizationId is
    deprecated in favor of organizationLinks in Keycloak 26.8).

    Args:
    - connection (KeycloakConnection): the Keycloak connection to use
    - organization (OrganizationPage): an organization linked to Keycloak
    Returns:
    - list[IdentityProviderRepresentation]: the linked IdPs
    """

    return connection.client.list(
        f"organizations/{organization.sso_organization_id}/{ORG_IDP_ASSOCIATION}",
        IdentityProviderRepresentation,
    )


def adopt_identity_provider(
    organization, keycloak_idp, *, metadata_source=None, actor=None
):
    """
    Record an IdP that ol-infrastructure created, without changing Keycloak.

    The record is pulumi_managed, so the dashboard lists it and the
    provisioning API refuses to change it until release_pulumi_identity_provider
    runs. That happens once the IdP is out of Pulumi state.

    The lifecycle state comes from Keycloak's `enabled`. Testing and active
    set the same Keycloak flags (IDP_STATE_KEYCLOAK_FLAGS), so an enabled IdP
    is recorded as active: Pulumi only declares IdPs partners sign in through.
    No metadata is fetched, so metadata_artifact stays empty. The attribute
    mappers aren't stored here at all; they are read from Keycloak whenever
    they're needed.

    Args:
    - organization (OrganizationPage): the organization Keycloak links it to
    - keycloak_idp (IdentityProviderRepresentation): the IdP as Keycloak has it
    - metadata_source (str): the metadata URL or XML to record, for an IdP
      whose source Keycloak doesn't hold or holds wrongly; derived from
      Keycloak's config when omitted
    - actor (User): who ran the adoption, for the audit trail
    Returns:
    - OrganizationIdentityProvider: the new record
    Raises:
    - IdentityProviderNotAdoptableError: it isn't SAML or OIDC, or no source
      was supplied and Keycloak holds no metadata URL or issuer for it
    - AliasCollisionError: the alias is already recorded here
    """

    metadata_source = adoption_metadata_source(keycloak_idp, metadata_source)
    lifecycle_state = IDP_STATE_ACTIVE if keycloak_idp.enabled else IDP_STATE_DISABLED

    with transaction.atomic():
        if OrganizationIdentityProvider.objects.filter(
            alias=keycloak_idp.alias
        ).exists():
            msg = f"An identity provider with alias '{keycloak_idp.alias}' already exists."
            raise AliasCollisionError(msg)

        identity_provider = OrganizationIdentityProvider.objects.create(
            organization=organization,
            alias=keycloak_idp.alias,
            protocol=keycloak_idp.provider_id,
            lifecycle_state=lifecycle_state,
            display_name=keycloak_idp.display_name or "",
            internal_id=keycloak_idp.internal_id or "",
            metadata_source=metadata_source,
            pulumi_managed=True,
        )
        _audit(
            organization,
            PROVISIONING_ACTION_IDP_ADOPTED,
            actor=actor,
            identity_provider_alias=keycloak_idp.alias,
            data_after={
                "protocol": keycloak_idp.provider_id,
                "display_name": identity_provider.display_name,
                "lifecycle_state": lifecycle_state,
                # An inline XML source is recorded, but not copied into the
                # audit row.
                "metadata_source": (
                    metadata_source
                    if not metadata_source.lstrip().startswith("<")
                    else "(inline XML)"
                ),
                "pulumi_managed": True,
            },
        )

    return identity_provider


def release_pulumi_identity_provider(identity_provider, *, actor=None):
    """
    Let the provisioning API change an IdP that Pulumi no longer declares.

    Run once the IdP is out of Pulumi state (removed from olapps.py and
    deployed with retain_on_delete), so a later change isn't reverted.

    Args:
    - identity_provider (OrganizationIdentityProvider): the IdP to release
    - actor (User): who released it, for the audit trail
    Returns:
    - OrganizationIdentityProvider: the updated record
    """

    with transaction.atomic():
        identity_provider = _locked(identity_provider)
        if not identity_provider.pulumi_managed:
            return identity_provider

        identity_provider.pulumi_managed = False
        identity_provider.save()
        _audit(
            identity_provider.organization,
            PROVISIONING_ACTION_IDP_UPDATED,
            actor=actor,
            identity_provider_alias=identity_provider.alias,
            data_before={"pulumi_managed": True},
            data_after={"pulumi_managed": False},
        )

    return identity_provider


def _replace_metadata_config(
    config, identity_provider, metadata_artifact, metadata_url
):
    """
    Swap the metadata-derived keys in an IdP's Keycloak config for new ones.

    Drops what the old document put there before applying the new one.
    Overlaying would leave any key the new document does not define - an old
    SAML signing certificate, an OIDC logout endpoint the partner removed -
    live in Keycloak while our artifact says it is gone. The stored artifact is
    exactly the set of keys metadata owns, so the credentials and the lifecycle
    flags are untouched.

    Args:
    - config (dict): the IdP's current Keycloak config, modified in place
    - identity_provider (OrganizationIdentityProvider): the IdP being updated
    - metadata_artifact (dict): what Keycloak parsed out of the new document
    - metadata_url (str): the new metadata URL, if the source is a URL
    """

    for stale_key in identity_provider.metadata_artifact or {}:
        config.pop(stale_key, None)

    config.update(metadata_artifact)

    if identity_provider.protocol == IDP_PROTOCOL_SAML:
        # Whichever source is not in use has to be turned off explicitly. An
        # IdP created from a URL keeps re-reading that URL otherwise, so an
        # operator who replaces it with uploaded XML gets a 200 and a realm
        # still following the descriptor they just replaced.
        config.update(
            {
                "metadataDescriptorUrl": metadata_url or "",
                "useMetadataDescriptorUrl": "true" if metadata_url else "false",
            }
        )


def _updated_identity_provider_config(  # noqa: PLR0913
    config,
    identity_provider,
    *,
    metadata_artifact,
    metadata_url,
    client_id,
    client_secret,
):
    """
    Return an IdP's Keycloak config with an update's changes applied.

    Args:
    - config (dict): the IdP's current Keycloak config, left as it is
    - identity_provider (OrganizationIdentityProvider): the IdP being updated
    - metadata_artifact (dict): what Keycloak parsed out of a new document, or None
    - metadata_url (str): the new metadata URL, if the source is a URL
    - client_id (str): the new OIDC client ID, or None
    - client_secret (str): the new OIDC client secret, or None
    Returns:
    - dict: the config to write
    """

    config = dict(config)

    if metadata_artifact is not None:
        _replace_metadata_config(
            config, identity_provider, metadata_artifact, metadata_url
        )
    if client_id is not None:
        config["clientId"] = client_id
    if client_secret is not None:
        config["clientSecret"] = client_secret

    return config


def _identity_provider_update_diff(  # noqa: PLR0913
    identity_provider,
    *,
    config_before,
    config_after,
    display_name,
    metadata_source,
    rotated_secret,
):
    """
    Build the before/after pair recording what an IdP update changed.

    The client secret is the one thing that is recorded without its value:
    that a rotation happened is what an auditor needs, and the audit table is
    readable by anyone who can read the change history.

    Args:
    - identity_provider (OrganizationIdentityProvider): the IdP being updated
    - config_before (dict): its Keycloak config as read
    - config_after (dict): its Keycloak config as written
    - display_name (str): the new display name, or None
    - metadata_source (str): the new metadata source, or None
    - rotated_secret (bool): whether a new client secret was sent
    Returns:
    - tuple[dict, dict]: what the audit record holds as before and after
    """

    changed_keys = sorted(
        key
        for key in config_before.keys() | config_after.keys()
        if key != "clientSecret" and config_before.get(key) != config_after.get(key)
    )

    data_before = {}
    data_after = {}

    if changed_keys:
        data_before["config"] = {key: config_before.get(key) for key in changed_keys}
        data_after["config"] = {key: config_after.get(key) for key in changed_keys}
    if rotated_secret:
        data_after["client_secret_rotated"] = True
    if display_name is not None and display_name != identity_provider.display_name:
        data_before["display_name"] = identity_provider.display_name
        data_after["display_name"] = display_name
    if metadata_source:
        data_before["metadata_source"] = identity_provider.metadata_source
        data_after["metadata_source"] = metadata_source

    return data_before, data_after


def update_identity_provider(  # noqa: PLR0913
    identity_provider,
    *,
    display_name=None,
    metadata_url=None,
    metadata_xml=None,
    client_id=None,
    client_secret=None,
    attribute_map=None,
    attribute_name_map=None,
    connection=None,
    actor=None,
):
    """
    Update an identity provider in place.

    The alternative is delete and recreate, and Keycloak's IdP delete runs
    `preRemove` on the provider, which deletes every user's federated identity
    link to it. Those users then have to go back through first-broker-login.
    Rotating a client secret or fixing one mapper must not cost that, which is
    why this exists.

    Keycloak's IdP PUT replaces rather than merges, so this reads the current
    representation and writes it back with the changes applied - including the
    lifecycle flags, which keeps the transition machinery the only thing that
    moves them. A client secret that is not being changed comes back from
    Keycloak masked and is written back masked; Keycloak restores the stored
    value when it sees the sentinel (IdentityProviderResource.updateIdpFromRep,
    Keycloak main). The alias cannot change here and Keycloak rejects it too.

    The IdP write and the mapper writes are separate Keycloak writes, made after
    our save, so a failure between them rolls our row back and leaves Keycloak
    with the new IdP config and only some of the mapper changes. Every step is
    idempotent for the same request body, so the recovery is to send the same
    PATCH again; unlike a create, there is nothing half-made to delete.

    Args:
    - identity_provider (OrganizationIdentityProvider): the IdP to update
    - display_name (str): new display name, if changing
    - metadata_url (str): new metadata or OIDC discovery URL, if changing
    - metadata_xml (str): new SAML metadata document, if changing
    - client_id (str): new OIDC client ID, if changing
    - client_secret (str): new OIDC client secret, if rotating
    - attribute_map (dict): user attribute -> SAML friendly name / OIDC claim
    - attribute_name_map (dict): user attribute -> SAML attribute name
    - connection (KeycloakConnection): an existing connection, if any
    Returns:
    - OrganizationIdentityProvider: the updated record
    """

    # Before the metadata parse, which asks Keycloak to fetch the new source.
    _refuse_pulumi_managed(identity_provider)
    connection = connection or KeycloakConnection()

    metadata_source = metadata_url or metadata_xml
    metadata_artifact = None

    if metadata_source:
        metadata_artifact = parse_identity_provider_metadata(
            identity_provider.protocol,
            metadata_url=metadata_url,
            metadata_xml=metadata_xml,
            connection=connection,
        )

    update_mappers = attribute_map is not None or attribute_name_map is not None

    with transaction.atomic():
        identity_provider = _locked_unmanaged(identity_provider)

        keycloak_idp = connection.identity_providers.get(identity_provider.alias)
        payload = keycloak_idp.model_dump(by_alias=True, exclude_none=True)
        config_before = dict(payload.get("config") or {})
        config = _updated_identity_provider_config(
            config_before,
            identity_provider,
            metadata_artifact=metadata_artifact,
            metadata_url=metadata_url,
            client_id=client_id,
            client_secret=client_secret,
        )
        if display_name is not None:
            payload["displayName"] = display_name

        payload["config"] = config

        data_before, data_after = _identity_provider_update_diff(
            identity_provider,
            config_before=config_before,
            config_after=config,
            display_name=display_name,
            metadata_source=metadata_source,
            rotated_secret=client_secret is not None,
        )

        if update_mappers:
            existing_mappers = _attribute_importer_mappers(
                connection, identity_provider.alias
            )
            # Changed or deleted in Keycloak once the update runs, so the audit
            # record is the only place the set an operator edited can still be
            # read.
            data_before["attribute_mappers"] = [
                {"name": mapper.name, "config": mapper.config}
                for mapper in existing_mappers
            ]
            data_after["attribute_map"] = attribute_map or {}
            data_after["attribute_name_map"] = attribute_name_map or {}

        if display_name is not None:
            identity_provider.display_name = display_name
        if metadata_artifact is not None:
            # The artifact stays what Keycloak parsed and nothing else: this
            # field is served back over the API, and an OIDC update carries a
            # secret.
            identity_provider.metadata_source = metadata_source
            identity_provider.metadata_artifact = metadata_artifact
            identity_provider.metadata_fetched_at = now_in_utc()

        identity_provider.save()
        # A body that repeats the current values changes nothing. The writes
        # above still run, so re-sending a PATCH stays the recovery for a
        # half-applied one, but an empty record would only pad the history.
        if data_before or data_after:
            _audit(
                identity_provider.organization,
                PROVISIONING_ACTION_IDP_UPDATED,
                actor=actor,
                identity_provider_alias=identity_provider.alias,
                data_before=data_before,
                data_after=data_after,
            )

        connection.identity_providers.update(identity_provider.alias, payload)
        if update_mappers:
            _update_attribute_mappers(
                connection,
                identity_provider.alias,
                identity_provider.protocol,
                existing_mappers,
                attribute_map,
                attribute_name_map,
            )

    return identity_provider


def refresh_identity_provider_metadata(
    identity_provider, *, connection=None, actor=None
):
    """
    Re-fetch the IdP's metadata and store what came back.

    An explicit operation, never a side effect of an unrelated change. On
    failure the stored artifact is left exactly as it was - that is the whole
    reason it is stored.

    Args:
    - identity_provider (OrganizationIdentityProvider): the IdP to refresh
    - connection (KeycloakConnection): an existing connection, if any
    - actor (User): who asked for this, for the audit trail
    Returns:
    - OrganizationIdentityProvider: the refreshed record
    """

    connection = connection or KeycloakConnection()

    with transaction.atomic():
        # Locked before the fetch, so an update that changes the source while
        # this is fetching cannot be overwritten with the old source's metadata.
        identity_provider = _locked_unmanaged(identity_provider)
        source = identity_provider.metadata_source
        metadata_url = source if not source.lstrip().startswith("<") else None

        config = parse_identity_provider_metadata(
            identity_provider.protocol,
            metadata_url=metadata_url,
            metadata_xml=source if metadata_url is None else None,
            connection=connection,
        )

        keycloak_idp = connection.identity_providers.get(identity_provider.alias)
        payload = keycloak_idp.model_dump(by_alias=True, exclude_none=True)
        keycloak_config = dict(payload.get("config") or {})
        _replace_metadata_config(
            keycloak_config, identity_provider, config, metadata_url
        )
        payload["config"] = keycloak_config

        before = identity_provider.metadata_artifact or {}
        changed_keys = sorted(
            key
            for key in before.keys() | config.keys()
            if before.get(key) != config.get(key)
        )

        identity_provider.metadata_artifact = config
        identity_provider.metadata_fetched_at = now_in_utc()

        identity_provider.save()
        # Only the keys that changed. A refresh that finds nothing new is still
        # recorded, as an empty diff, because "somebody checked" is worth
        # knowing when a partner rotates a certificate.
        _audit(
            identity_provider.organization,
            PROVISIONING_ACTION_IDP_METADATA_REFRESHED,
            actor=actor,
            identity_provider_alias=identity_provider.alias,
            data_before={key: before.get(key) for key in changed_keys},
            data_after={key: config.get(key) for key in changed_keys},
        )

        connection.identity_providers.update(identity_provider.alias, payload)

    return identity_provider


def transition_identity_provider(
    identity_provider, state, *, connection=None, actor=None
):
    """
    Move an identity provider to a new lifecycle state.

    The only thing that moves the lifecycle, and it writes Keycloak's own
    enabled/hideOnLogin in the same operation so our record and the realm cannot
    drift.

    Args:
    - identity_provider (OrganizationIdentityProvider): the IdP to move
    - state (str): the lifecycle state to move to
    - connection (KeycloakConnection): an existing connection, if any
    - actor (User): who asked for this, for the audit trail
    Returns:
    - OrganizationIdentityProvider: the updated record
    Raises:
    - InvalidLifecycleTransitionError: the transition is not allowed
    """

    connection = connection or KeycloakConnection()

    with transaction.atomic():
        identity_provider = _locked_unmanaged(identity_provider)
        current = identity_provider.lifecycle_state

        if state not in IDP_ALLOWED_TRANSITIONS[current]:
            msg = (
                f"Cannot move identity provider '{identity_provider.alias}' from "
                f"'{current}' to '{state}'."
            )
            raise InvalidLifecycleTransitionError(msg)

        keycloak_idp = connection.identity_providers.get(identity_provider.alias)
        payload = keycloak_idp.model_dump(by_alias=True, exclude_none=True)
        payload.update(IDP_STATE_KEYCLOAK_FLAGS[state])

        identity_provider.lifecycle_state = state
        identity_provider.save()
        _audit(
            identity_provider.organization,
            PROVISIONING_ACTION_IDP_TRANSITIONED,
            actor=actor,
            identity_provider_alias=identity_provider.alias,
            data_before={"lifecycle_state": current},
            data_after={"lifecycle_state": state},
        )

        connection.identity_providers.update(identity_provider.alias, payload)

    return identity_provider


def delete_identity_provider(identity_provider, *, connection=None, actor=None):
    """
    Unlink and delete an identity provider.

    Args:
    - identity_provider (OrganizationIdentityProvider): the IdP to delete
    - connection (KeycloakConnection): an existing connection, if any
    - actor (User): who asked for this, for the audit trail
    Raises:
    - OrganizationNotProvisionedError: the organization has no Keycloak record
    """

    # Creation requires a provisioned organization, so this looks unreachable -
    # but sso_organization_id is nullable and can be blanked outside the API
    # after the IdP exists. Without the guard the unlink 502s and the IdP can
    # never be deleted, with a message blaming Keycloak.
    connection = connection or KeycloakConnection()

    with transaction.atomic():
        identity_provider = _locked_unmanaged(identity_provider)
        _require_provisioned(identity_provider.organization)
        _audit(
            identity_provider.organization,
            PROVISIONING_ACTION_IDP_DELETED,
            actor=actor,
            identity_provider_alias=identity_provider.alias,
            data_before={
                "protocol": identity_provider.protocol,
                "display_name": identity_provider.display_name,
                "lifecycle_state": identity_provider.lifecycle_state,
                "metadata_source": identity_provider.metadata_source,
            },
        )
        identity_provider.delete()

        connection.organizations.disassociate(
            ORG_IDP_ASSOCIATION,
            identity_provider.organization.sso_organization_id,
            identity_provider.alias,
        )
        connection.identity_providers.delete(identity_provider.alias)
