"""Exceptions for the B2B app."""


class SourceCourseIncompleteError(Exception):
    """
    Raised if the source course being added to a contract is incomplete.

    Specifically, this is raised if the source course passed to create_contract_run
    doesn't have any course runs. We need at least one to clone.
    """


class TargetCourseRunExistsError(Exception):
    """Raised if the target course run we're trying to create already exists."""


class KeycloakAdminImproperlyConfiguredError(Exception):
    """Raised if Keycloak admin client is improperly configured."""


class AliasCollisionError(Exception):
    """
    Raised when a Keycloak alias is already taken.

    Organization and identity provider aliases are realm-wide, and the realm is
    shared with the resources Pulumi still declares, so an alias that is free in
    our own tables can still collide. Creating one anyway would break the next
    pulumi up that declares the same name.
    """


class IdentityProviderNotAdoptableError(Exception):
    """
    Raised when an identity provider in Keycloak can't be recorded here.

    Every OrganizationIdentityProvider needs a metadata source to refresh from.
    Keycloak keeps one for a SAML IdP only when it was configured from a
    metadata URL, and for an OIDC IdP only as its issuer, so an IdP built from
    inline XML has nothing to record unless the caller supplies the source.
    Other provider types can't be recorded at all.
    """


class IdentityProviderPulumiManagedError(Exception):
    """
    Raised when changing an identity provider that Pulumi still declares.

    The next pulumi up would revert the change. A metadata refresh is worse:
    it replaces settings Pulumi set deliberately (e.g. signed AuthnRequests)
    with whatever the partner's metadata says, which can break logins until
    that next deploy.
    """


class OrganizationNameCollisionError(Exception):
    """
    Raised when a new organization's name would reuse an existing page slug.

    The name becomes the OrganizationPage slug, which Wagtail requires to be
    unique under the organization index. Names that differ only in case or
    punctuation slugify to the same thing, so they collide too.
    """


class InvalidLifecycleTransitionError(Exception):
    """Raised when an identity provider is asked to skip a lifecycle state."""


class OrphanedKeycloakOrganizationError(Exception):
    """
    Raised when a Keycloak organization is left behind by a failed create.

    The organization creation saga compensates for a failed MITx Online write by
    deleting the Keycloak organization it just made. When that compensating
    delete also fails, the organization is orphaned and this is raised with its
    ID so the caller can surface it.
    """


class OrganizationNotProvisionedError(Exception):
    """
    Raised when an organization has no Keycloak counterpart to act on.

    An OrganizationPage with a null sso_organization_id cannot be updated in
    Keycloak, because there is nothing there to update. Roughly 24 production
    organizations are in this state, inherited from mitodl/hq#10552 and from
    the b2b_contract create --create path that made them; they need backfilling
    through this API rather than patching.
    """


class OrganizationKeyPrefixInUseError(Exception):
    """
    Raised when an organization's courseware ID prefix changes after use.

    create_contract_run_key builds every contract run's courseware ID from
    org_key_prefix and org_key, and finds a course's last run by that ID's
    prefix, so a changed prefix would split one org's runs across two keys.
    """


class ContractVariantError(Exception):
    """Raised when a change to a contract's variant sets is not allowed."""


class ContractProgramOrderError(Exception):
    """Raised when a program order doesn't name each of a contract's programs once."""
