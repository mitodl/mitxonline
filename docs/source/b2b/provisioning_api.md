# Provisioning API

The provisioning API is how MIT staff set up a B2B customer: the Keycloak
organization, its identity provider (IdP), and the contracts that give its
members access to courseware. It lives under `/api/v0/b2b/provisioning/` and is
staff-only.

Most people will use it through the staff dashboard's B2B Organizations
section, which covers organizations, onboarding state, IdPs, the change
history and contracts. A contract's page there creates and edits the contract,
adds, removes and orders courseware, shows how far the edX clones and
enrollment codes have got, and assigns and expires codes. Variant sets have
routes and no UI yet. The Wagtail contract page is read-only, and contracts
can't be created there. This
page is the reference for engineers working on the API or the UI, and for
anyone who needs to know what a button in the dashboard actually does.

The design came from the B2B onboarding RFC,
<https://github.com/mitodl/hq/discussions/12784>. It uses a few labels from
that RFC: C1 is this API's organization and IdP routes, C2 is a future
partner-facing self-service SSO wizard, C3 is contract setup, and C4 is manager
designation through Keycloak organization groups.

## What it owns

Before this API, a new customer's Keycloak resources were declared in a Pulumi
PR against `ol-infrastructure`'s `olapps.py`. The MITx Online
`OrganizationPage` only appeared once `reconcile_keycloak_orgs()` next ran,
which is up to `KEYCLOAK_ORG_SYNC_FREQUENCY` (24 hours by default) later.

Keycloak ownership is now split:

- Pulumi keeps the realm, authentication flows, client scopes, clients and
  service-account role grants.
- This API owns Keycloak organizations, their domains, IdPs, IdP attribute
  mappers and org-to-IdP links, along with the MITx Online records that go with
  them (`OrganizationPage`, `OrganizationOnboarding`,
  `OrganizationIdentityProvider`, `ContractPage`).

Pulumi only deletes resources that are in its own state, so an organization
created here is invisible to it and won't be removed by a `pulumi up`. The
hazard between the two systems is alias collision. Organization and IdP
aliases are realm-wide, and an alias this API claims will fail a later Pulumi
deploy that declares the same name. Every create checks the whole realm
(paging through it, since Keycloak returns only 10 items when no page size is
given) and returns 409 if the alias is taken.

The organizations Pulumi already declares are still Pulumi's. Don't modify one
of them through this API; the next `pulumi up` will revert the change.

### Adopting the IdPs Pulumi created

An organization's IdPs show in the staff dashboard only when they have an
`OrganizationIdentityProvider` row, and only this API wrote those, so the IdPs
Pulumi created were missing there. `manage.py adopt_keycloak_identity_providers
[--dry-run] [--source ALIAS=URL_OR_PATH ...] [org_key ...]` records each IdP
that Keycloak links to an organization here (read from
`organizations/{id}/identity-providers`) and has no row yet. It doesn't write to
Keycloak, it's audited as "Identity provider adopted", and recorded IdPs are
skipped, so it is safe to re-run. A Keycloak error listing one organization's
IdPs is reported and the run carries on with the rest. A run without org keys
also lists the realm IdPs that no organization here links to; those aren't
recorded. Org keys limit which organizations' IdPs are recorded, but every
linked organization is still read, so an IdP Keycloak links to more than one
organization is found and skipped: a row belongs to one organization, and
deleting the IdP through it would remove it for the others. Pulumi links each
IdP to one organization, so only a link added in the Keycloak console can
cause this.

An adopted IdP is recorded as follows:

- `lifecycle_state` is `active` if Keycloak has it enabled and `disabled`
  otherwise. Testing and active set the same Keycloak flags, and Pulumi only
  declares IdPs partners sign in through.
- `metadata_source` is a SAML IdP's `metadataDescriptorUrl`, or
  `{issuer}/.well-known/openid-configuration` for an OIDC IdP. `--source` sets
  it instead, as a URL or a file holding the metadata XML. Use it for a SAML IdP
  Pulumi configured from inline XML (pass the saved copy from
  `ol-infrastructure`'s `files/olapps/`), and for an OIDC IdP whose discovery
  URL isn't under its issuer. An IdP with no source, or of another provider
  type, is reported and skipped without failing the run.
- `metadata_artifact` stays empty.
- `pulumi_managed` is set.

The provisioning API refuses to edit, refresh, transition or delete a
`pulumi_managed` IdP (409), and the dashboard shows it as "Managed by Pulumi"
with no actions. Pulumi would revert those changes on its next run, and a
refresh is worse than reverted: it replaces settings Pulumi chose on purpose
with whatever the partner's metadata says (e.g. turning off signed
AuthnRequests a partner asked for), which can break logins until that run.
Once an IdP has left Pulumi state, `manage.py release_pulumi_identity_providers
ALIAS ...` clears the flag, audited as an IdP update, and the API can change it.

Releasing doesn't make a refresh safe. A refresh still replaces every setting
the partner's metadata covers, and with Pulumi gone nothing puts a deliberate
override back. Before refreshing a released IdP, check its old `olapps.py`
block for overrides such as `want_authn_requests_signed` (UKM) or
`name_id_format` (NTUA). Keeping those through a refresh is still to do, and
has to land before the Pulumi handover releases any IdP.

## Organizations

```
GET    /api/v0/b2b/provisioning/organizations/
POST   /api/v0/b2b/provisioning/organizations/
GET    /api/v0/b2b/provisioning/organizations/{org_key}/
PATCH  /api/v0/b2b/provisioning/organizations/{org_key}/
PUT    /api/v0/b2b/provisioning/organizations/{org_key}/logo/
DELETE /api/v0/b2b/provisioning/organizations/{org_key}/logo/
POST   /api/v0/b2b/provisioning/organizations/{org_key}/onboarding/
GET    /api/v0/b2b/provisioning/organizations/{org_key}/events/
```

`POST` body:

```json
{
  "name": "Example University",
  "org_key": "EXAMPLEU",
  "org_key_prefix": "UAI_",
  "domains": ["example.edu"],
  "description": "",
  "redirect_url": "https://learn.mit.edu/dashboard/organization/exampleu"
}
```

Creating an organization writes to Keycloak first, then creates the
`OrganizationPage` and its onboarding record in one database transaction. If
the database write fails, the Keycloak organization is deleted again. If that
delete also fails, the API returns 500 naming the orphaned Keycloak
organization, and the reconciler adopts the organization on its next run.

The Keycloak alias is the `org_key`. This matters because the reconciler
derives `org_key` from the alias when it adopts an organization, and `org_key`
is part of every B2B courseware ID (`course-v1:{org_key_prefix}{org_key}+...`).
For the same reason `org_key` can't be changed after creation, and a `PATCH`
that includes it gets a 400. Keycloak doesn't allow an organization's alias to
change either.

`PATCH` accepts `name`, `description`, `redirect_url`, `domains` and
`org_key_prefix`. `domains` replaces the whole list. `org_key_prefix` only
lives in MITx Online, so it can be corrected until the organization has a
contract run. Once a run has been added to one of its contracts, a `PATCH`
that changes it gets a 409. A run counts while it is linked to one of
the organization's contracts, and afterwards too if its ID starts with
`course-v1:{org_key_prefix}{org_key}+`, so removing every run from a contract
doesn't unlock a prefix that is already in use. A run built with some other
prefix (e.g. by `b2b_courseware --prefix`) only counts while it is linked, so
once it is unlinked the prefix can change again. A response about one
organization (retrieve, create, `PATCH` and the logo routes) has
`contract_runs_exist`, which says whether the prefix is locked. The list leaves
it out, since it would mean searching the course runs for every organization.

Domains are written to Keycloak as verified, with no verification step. That's
acceptable while MIT staff are the ones asserting domains. It won't be once C2
lets a partner assert their own, so domain verification (DNS TXT or email) has
to exist before C2 ships.

`domains` and `redirect_url` are stored only in Keycloak. The detail response
reads them back from Keycloak on every request, so it shows what's actually
configured. The list response doesn't make a Keycloak call per row, so those
two fields are null there. The list filters on `q` (name or org key) and
`onboarding_state`.

### Logo

`PUT .../logo/` takes a multipart body with one `logo` file, which must be an
image Pillow can open (the same check the Wagtail form made). `DELETE
.../logo/` clears it. Both return the organization with `logo` as a URL (or
null), and both are audited.

The logo is stored only in MITx Online, so these routes work for an
organization with no Keycloak record and don't call Keycloak; `domains` and
`redirect_url` are null in their responses, as in the list. A replaced file is
left in storage because older Wagtail revisions still name it. Every field on
the Wagtail organization page's content tab is read-only, logo included; the
Promote tab still allows editing the slug.

### Onboarding state

Each organization has one `OrganizationOnboarding` record answering "how far
along is this customer". The states, in order: `requested`, `org_created`,
`idp_configured`, `idp_validated`, `contract_ready`, `live`. `blocked` can be
set from any state, with the reason in `notes`.

The state is descriptive. Staff set it with `POST .../onboarding/`, and nothing
in the API checks it before allowing an action. Organizations created here
start at `org_created`, and so do organizations the reconciler adopts.

### Change history

Every change made through the provisioning functions writes an
`OrganizationProvisioningAudit` row in the same transaction: organization
create and update, logo changes, onboarding changes, and IdP create, update, transition,
metadata refresh and delete. Each row records who made the change and the data before
and after it. `GET .../events/` returns them newest first.

Partner SSO changes used to go through PR review in Pulumi. We decided on
2026-09-18 not to add an approval step before an IdP goes active, so this
history is the control that replaces that review. OIDC client secrets are never
written to it. Contract changes aren't audited here.

## Identity providers

```
GET    /api/v0/b2b/provisioning/organizations/{org_key}/identity-providers/
POST   /api/v0/b2b/provisioning/organizations/{org_key}/identity-providers/
GET    /api/v0/b2b/provisioning/organizations/{org_key}/identity-providers/{alias}/
PATCH  /api/v0/b2b/provisioning/organizations/{org_key}/identity-providers/{alias}/
DELETE /api/v0/b2b/provisioning/organizations/{org_key}/identity-providers/{alias}/
POST   /api/v0/b2b/provisioning/organizations/{org_key}/identity-providers/{alias}/refresh-metadata/
POST   /api/v0/b2b/provisioning/organizations/{org_key}/identity-providers/{alias}/transition/
POST   /api/v0/b2b/provisioning/parse-metadata/
```

`POST` body for SAML:

```json
{
  "protocol": "saml",
  "alias": "exampleu",
  "display_name": "Example University",
  "metadata_url": "https://idp.example.edu/metadata.xml",
  "attribute_map": {"email": "mail", "firstName": "givenName"}
}
```

SAML takes exactly one of `metadata_url` or `metadata_xml`, and at least one
of `attribute_map` (matched by the attribute's FriendlyName) or
`attribute_name_map` (matched by its Name). A SAML IdP with no mappers logs
users in with no email or name. OIDC takes `discovery_url`, `client_id` and
`client_secret`; attribute mappings are optional.

Keycloak's `identity-provider/import-config` parses the metadata. The parsed
config is stored on the `OrganizationIdentityProvider` as `metadata_artifact`,
along with where it came from. Metadata is only fetched again when someone
calls `refresh-metadata`. A refresh replaces the parsed config, so a key the
partner's metadata no longer defines (e.g. a withdrawn certificate or logout
endpoint) is removed from Keycloak too. If the partner's endpoint is down, the
refresh returns 502 and the stored config is left as it was. The OIDC client secret is
sent to Keycloak but never stored in MITx Online.

`parse-metadata` runs the same parse without creating anything, so staff can
check what Keycloak reads from a partner's metadata first. It's staff-only
because the URL form makes Keycloak fetch an address the caller supplies. Any
version of it exposed to partners needs an allowlist and a rate limit.

Each IdP response includes `service_provider`: the SP entity ID, the SAML ACS
URL or OIDC redirect URI, and the SP metadata URL. These are the values to
send to the partner.

An IdP alias is chosen by staff, not derived from `org_key`, because one
organization can have more than one IdP.

`GET` on a single IdP also returns `attribute_map` and `attribute_name_map`,
read from Keycloak's attribute-importer mappers at request time, so it returns
502 when that Keycloak call fails. The list and an organization's nested
`identity_providers` leave them out, because they would cost a Keycloak call
per IdP.

### Editing an identity provider

`DELETE` on an IdP is destructive beyond this API. Keycloak's IdP delete also
deletes every user's federated identity link to that alias, so everyone who
has signed in through the IdP has to re-link on their next login. `PATCH`
exists so that rotating an OIDC client secret, pointing at new metadata or
fixing a mapper doesn't cost that.

`PATCH` takes any of these, and only the fields sent are changed:

| Field | Protocol | Notes |
| --- | --- | --- |
| `display_name` | both | The only field that may be sent blank |
| `metadata_url`, `metadata_xml` | SAML | At most one. The metadata is parsed again and replaces the stored config |
| `discovery_url` | OIDC | Parsed again, the same as SAML metadata |
| `client_id`, `client_secret` | OIDC | The secret goes to Keycloak and is never stored or audited |
| `attribute_map`, `attribute_name_map` | see below | Replace the IdP's attribute mappers |

The attribute maps replace the whole set of attribute mappers, they don't
merge into it. For SAML, send both maps together (an empty object for the one
with no entries), because sending one alone would delete the other's mappers.
A user attribute can be in only one of the two, and the pair can't leave a
SAML IdP with no mappers. OIDC takes `attribute_map` only, and an empty
object clears its mappers. To change one mapping, read the current maps from
the IdP's `GET` and send them back with the change. Mappers of other types
added in the Keycloak console are left alone.

Mappers are updated in place. An unchanged mapping leaves its mapper alone, a
changed one keeps the rest of its config (sync mode, SAML name format, the
mapper's name), a removed one is deleted, and a new one is created with
`syncMode` `INHERIT` and, for SAML, the URI name format. Where two mappers
import the same user attribute, the `GET` shows the later one and only that
one is edited. A mapper with no user attribute or no source isn't shown and
isn't touched.

`alias` and `protocol` can't be changed. Sending either is a 400, and so is a
field that belongs to the other protocol or a body with no fields. The
lifecycle state doesn't change here, only through `transition/`.

The update writes the IdP to Keycloak, then updates the mappers, then saves
the MITx Online record, with no compensation. If a step fails, Keycloak is
ahead of MITx Online and may have only some of the mapper changes. Send the
same `PATCH` again to finish it.

### Lifecycle

New IdPs start in `draft`. `transition/` is the only way to change the state,
and it updates Keycloak's `enabled` and `hideOnLogin` flags in the same call,
so MITx Online and Keycloak can't disagree about it.

| State | Keycloak `enabled` | Keycloak `hideOnLogin` |
| --- | --- | --- |
| `draft` | `false` | `true` |
| `testing` | `true` | `true` |
| `active` | `true` | `true` |
| `disabled` | `false` | `true` |

`hideOnLogin` is always `true`, the same as the IdPs Pulumi manages. Partner
IdPs are reached through the organization's email-domain redirect or an
explicit `kc_idp_hint`, never through a button on the shared login page.
`testing` and `active` set the same Keycloak flags. What makes an IdP live for
users is the organization's domain routing, which is set on the organization,
not the IdP. The two states tell staff whether someone has logged in through
the IdP yet.

Allowed transitions:

| From | To |
| --- | --- |
| `draft` | `testing` |
| `testing` | `draft`, `active`, `disabled` |
| `active` | `testing`, `disabled` |
| `disabled` | `testing`, `active` |

There's no `draft` to `active` move. An IdP only goes live after someone has
logged in through it.

Each IdP response includes `login_url`, a link that signs a user in through
that IdP. Use it to test an IdP in `testing`, and give it to a partner whose
learners can't be routed by email domain. The API gateway builds the normal
login request and drops `kc_idp_hint`, so `/login/?kc_idp_hint=<alias>` doesn't
work. The link goes to Keycloak's authorization endpoint with the hint, and
Keycloak redirects to the gateway's login route once the user has a session.
Open it in a private window when testing, because a browser that is already
signed in to Keycloak is not sent to the IdP.

`login_url` is `null` unless `B2B_IDP_LOGIN_CLIENT_ID` and
`B2B_IDP_LOGIN_REDIRECT_URI` are set. `B2B_IDP_LOGIN_CLIENT_ID` is the Keycloak
client the link uses, and `B2B_IDP_LOGIN_REDIRECT_URI` is the gateway login URL
of the app partner learners land in.

## Contracts

```
GET    /api/v0/b2b/provisioning/organizations/{org_key}/contracts/
POST   /api/v0/b2b/provisioning/organizations/{org_key}/contracts/
GET    /api/v0/b2b/provisioning/organizations/{org_key}/contracts/{id}/
PATCH  /api/v0/b2b/provisioning/organizations/{org_key}/contracts/{id}/
POST   .../contracts/{id}/courseware/
POST   .../contracts/{id}/courseware/remove/
POST   .../contracts/{id}/programs/order/
GET    .../contracts/{id}/setup-status/
POST   .../contracts/{id}/retry-setup/
GET    .../contracts/{id}/codes/
POST   .../contracts/{id}/codes/expire/
POST   .../contracts/{id}/codes/assign/
GET    .../contracts/{id}/variants/
POST   .../contracts/{id}/variants/
PATCH  .../contracts/{id}/variants/{variant_id}/
POST   .../contracts/{id}/variants/sync/
```

These replace running `b2b_contract`, `b2b_courseware`, `b2b_codes` and
`check_contract_variant` by hand, using the same functions in
`b2b/contracts.py`. The management commands still work.

`POST` takes `name`, `membership_type` (required), `description`,
`welcome_message`, `welcome_message_extra`, `contract_start`, `contract_end`,
`max_learners`, `enrollment_fixed_price`, `google_sheet_target` and
`google_sheet_target_tab`. `PATCH` takes the same fields plus `active`.
`google_sheet_target` is the sheet's `https://docs.google.com/spreadsheets/`
URL, and blank (or `null`, stored as blank) means no sheet. A request that
sets the sheet or the tab must leave a contract with a sheet a non-blank
`google_sheet_target_tab`. After a `PATCH` to a contract that uses codes, the
enrollment code check runs and then writes the codes to the sheet. While none
of the contract's codes has a sheet location (`Discount.b2b_sheet_location`),
every code is written out from the top of the tab
(`ContractEnrollmentCodesSheetHandler.write_codes`, which overwrites the
rows). That is the case for a contract never written to a sheet, and after a
`PATCH` that changes the sheet or tab, which clears the locations. The write
sets them, so a failed one is retried by the next code check. Otherwise each
code is updated in its row, and a new one appended, so anything the customer
added to the sheet stays. A
contract that is inactive, ended or not yet started can still be read and
edited here, and switched back on. It stays out of `user.b2b_contracts`,
`run.b2b_contracts` and `organization.contracts`, which only return contracts
valid for use (`ContractPageManager`).

`courseware/` takes a program, course or course run readable ID. The contract
runs and their products exist once the call returns. The edX course clones and
enrollment codes are created afterwards by Celery tasks, and `setup-status`
reports what's still pending or has failed. `retry-setup` queues the failed
parts again. Adding the same courseware twice doesn't create a second run. A
run that already belongs to another contract is skipped and stays where it is.
A source run's ID is a 400 that names its course: contract runs are cloned from
a source run, so the course is what gets added.

Adding a program creates runs for each of its courses. A course with no source
run to clone (none at all, or none for the contract's variant sets) is skipped,
and the response's `courses_without_source_run` counts those courses. A course
that a contract run key can't be built for is skipped the same way and counted
in `courses_with_invalid_key`. That is a source run ID that isn't a valid
course key, or an organization key that can't go in one, in which case every
course is counted. The rest of the program is still added.
Adding a single course with no usable source run or with an invalid key is a
400. A contract with no variant sets has no usable source run for any course.

`programs/order/` takes `programs`, the readable IDs of every one of the
contract's programs in the order learners should see them. A list that leaves
one out, repeats one or names one the contract doesn't have is a 400 and
changes nothing, so an order built from a stale read of the contract is
refused.

`courseware/remove/` closes the removed runs to new enrollments. A run that
already has enrolled learners stays linked to the contract so they keep access.
A run another contract also holds is not closed and keeps its products and
codes. It is unlinked from this contract, unless this contract's learners are
enrolled in it. The codes this contract had for that run stay attached to the
run's product, because a code belongs to a product and not to a contract. If
this contract was the run's legacy `b2b_contract`, that moves to a contract
that still holds the run.

`variants/` lists the contract's variant sets, default first. Each set lists
the contract's courses (from its runs and its programs) that support the same
language, length and industry, whether each has a source run for it, and the
contract's run for it if there is one. A course still in the contract with a
source run and no contract run gets one from `variants/sync/`, or the next time
its courseware is added to the contract, as long as the set is active. The list
also shows a removed course whose closed run stays linked for its enrolled
learners, and a course outside the contract's programs whose run in it isn't
live. `variants/sync/` skips both. Each set also lists, as
`unsupported_courses`, the contract's courses with no active variant set of
their own that matches, so adding their courseware picks no source run for it.
`contract_run` is there too, since such a course can still have a run for the
set (e.g. its own set was turned off afterwards). `setup-status` and
`retry-setup` return the same report as `variants`. A missing run doesn't
change the setup status.
`POST` adds a set (`language`, `variant_length`, `variant_industry`,
`b2b_only`). It never adds a default, since every contract already has one, and
a set the contract already has, active or not, is a 400. Adding a set creates
no runs. `PATCH` takes `active` and `b2b_only`. An inactive set gets no new
runs and its runs drop out of the contract's course list, but they stay in the
contract and their enrollments are untouched, so turning it back on restores
them. The default set can't be turned off or made B2B-only. Variant set changes
are recorded in the organization's change history.

`variants/sync/` creates the runs the contract's courses are missing for its
active variant sets, so courseware added before a set doesn't have to be added
again course by course. It takes no body. A course and variant that already has
a run in the contract is left alone, so repeating the call creates nothing
more. Only courses still in the contract get runs: those of its programs, and
those with a live run in it. A removed course whose closed run stays linked for
its enrolled learners is skipped. The response lists `runs_created`,
`missing_source_runs` (a course supports the set and has no source run to
clone) and `failed` (a source run exists and the contract run was not created,
e.g. the course has no default variant set, or its readable ID doesn't make a
valid run key). The new runs' edX clones are queued, and so is the enrollment
code check for a contract that uses codes.

The codes routes list a contract's enrollment codes, expire the unused ones,
and assign codes to people by email the same way the manager dashboard's bulk
assign does. They return redeemable codes, which is part of why every route
here requires staff, including reads.

The contract routes save the page without a Wagtail revision. A revision
holds the whole page as it was when it was saved, so `ContractPage` takes the
fields these routes write (`ContractPage.PROVISIONED_FIELDS`) from the stored
row whenever Wagtail loads or publishes one. Publishing an old revision
therefore can't put back a contract's old name, dates, seat cap, price or
Google Sheet. The same goes for its programs and their order, which are taken
from the stored rows too. Every field on the Wagtail contract page is
read-only and the page has no programs panel (it lists them, in order). One
gap is left: saving an unpublished contract page in Wagtail writes back the
programs as they were when the editor loaded them, so a program linked or
reordered through these routes during that one request is undone.

`description` and `welcome_message_extra` are Wagtail rich text. On the way in
each is reduced to the markup
Wagtail's editor stores (paragraphs, headings, bold, italic, lists, links);
anything else is stripped, including an image or media embedded through
Wagtail's editor.

## Errors

| Condition | Status |
| --- | --- |
| `org_key` or alias already used in MITx Online or the realm | 409 |
| Organization name gives a page slug that's already taken | 409 |
| Acting on an organization with no Keycloak organization | 409 |
| `org_key` sent on `PATCH` | 400 |
| `alias` or `protocol` sent on an IdP `PATCH` | 400 |
| Lifecycle transition not in the table above | 400 |
| Database write and compensating Keycloak delete both failed | 500 |
| A Keycloak admin API call failed | 502 |

A Keycloak failure is a 502, not a 500. MITx Online's records are unchanged,
so retrying is the right response. The "no Keycloak organization" 409 applies
to organizations created before Keycloak became the source of truth: they need
a Keycloak organization created and linked before this API can manage them.

## Reconciler

`reconcile_keycloak_orgs()` still runs on its Celery beat schedule, but it's no
longer the normal way an organization reaches MITx Online. It picks up
organizations created outside this API: the ones Pulumi still declares,
anything created in the Keycloak console, and any organization left behind by
a failed compensating delete. It pages through the whole realm and never
changes an existing `org_key`.

## Still open

- Pulumi handover. The per-organization resources Pulumi already declares
  need to be moved out of Pulumi state without deleting them from Keycloak.
  Recording their IdPs here (see "Adopting the IdPs Pulumi created") is the
  first step.
- Orphaned organizations. As of April 2026, about 24 `OrganizationPage`
  records from before Keycloak was the source of truth had no
  `sso_organization_id` (mitodl/hq#10552). They need Keycloak organizations created and their
  memberships reconciled.
- Domain verification, before C2.
- Where C2's partner invite token is stored. `OrganizationOnboarding` is the
  likely place, but it has no token field yet.
- A test-login flow.
- A variant set editor in the staff dashboard.
