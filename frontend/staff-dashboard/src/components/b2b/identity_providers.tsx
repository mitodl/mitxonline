import React from "react";
import { useApiUrl, useCustomMutation, useGo } from "@refinedev/core";
import { Button, Card, Descriptions, Dropdown, Modal, Space, Table, Tag, Typography } from "antd";
import { DeleteOutlined, DownOutlined, EditOutlined, PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";

import { IDP_ALLOWED_TRANSITIONS, PROVISIONING_RESOURCE, idpState } from "./constants";
import { useRefreshOrganization } from "./use_refresh_organization";
import { IOrganizationIdentityProvider, IProvisionedOrganization, IdpLifecycleState } from "interfaces";

const TRANSITION_WARNINGS: Partial<Record<IdpLifecycleState, string>> = {
    active:
        "Partner learners will be able to sign in through this identity provider. Only activate it after a test login through it has succeeded.",
    disabled: "Nobody will be able to sign in through this identity provider until it is moved back to Testing or Active.",
    draft: "The identity provider will be disabled in Keycloak.",
};

const Copyable: React.FC<{ value: string | null; empty?: string }> = ({ value, empty = "n/a" }) =>
    value ? <Typography.Text copyable code>{value}</Typography.Text> : <Typography.Text type="secondary">{empty}</Typography.Text>;

// What an operator hands the partner's IT team to configure their side.
const ServiceProviderDetails: React.FC<{ idp: IOrganizationIdentityProvider }> = ({ idp }) => (
    <Descriptions column={1} size="small" bordered>
        {idp.protocol === "saml" ? (
            <>
                <Descriptions.Item label="SP entity ID">
                    <Copyable value={idp.service_provider.entity_id} />
                </Descriptions.Item>
                <Descriptions.Item label="ACS URL">
                    <Copyable value={idp.service_provider.redirect_uri} />
                </Descriptions.Item>
                <Descriptions.Item label="SP metadata URL">
                    <Copyable value={idp.service_provider.metadata_url} />
                </Descriptions.Item>
            </>
        ) : (
            <Descriptions.Item label="Redirect URI">
                <Copyable value={idp.service_provider.redirect_uri} />
            </Descriptions.Item>
        )}
        <Descriptions.Item label="Login link">
            <Copyable value={idp.login_url} empty="Login client not configured" />
            {idp.login_url ? (
                <div>
                    <Typography.Text type="secondary">
                        Signs a user in through this identity provider once it is in Testing or Active. Open it in a
                        private window to test.
                    </Typography.Text>
                </div>
            ) : null}
        </Descriptions.Item>
        <Descriptions.Item label="Metadata source">
            <Typography.Text style={{ wordBreak: "break-all" }}>
                {idp.metadata_source.trimStart().startsWith("<") ? "Pasted XML document" : idp.metadata_source}
            </Typography.Text>
        </Descriptions.Item>
        <Descriptions.Item label="Metadata fetched">
            {idp.metadata_fetched_at ? dayjs(idp.metadata_fetched_at).format("YYYY-MM-DD HH:mm") : "never"}
        </Descriptions.Item>
        <Descriptions.Item label="Keycloak internal ID">
            <Copyable value={idp.internal_id || null} />
        </Descriptions.Item>
    </Descriptions>
);

export const IdentityProviders: React.FC<{ organization: IProvisionedOrganization }> = ({ organization }) => {
    const apiUrl = useApiUrl();
    const go = useGo();
    const { mutate, mutation: { isPending: isLoading } } = useCustomMutation();
    const base = `${apiUrl}/${PROVISIONING_RESOURCE}/${organization.org_key}/identity-providers`;

    const refresh = useRefreshOrganization(organization.org_key);

    const confirmAndRun = (title: string, content: string, run: () => void) =>
        Modal.confirm({ title, content, onOk: run });

    const transition = (idp: IOrganizationIdentityProvider, state: IdpLifecycleState) =>
        confirmAndRun(
            `Move ${idp.alias} to ${idpState(state)?.label ?? state}?`,
            TRANSITION_WARNINGS[state] ?? "",
            () =>
                mutate(
                    {
                        url: `${base}/${idp.alias}/transition/`,
                        method: "post",
                        values: { state },
                        successNotification: { type: "success", message: `${idp.alias} is now ${idpState(state)?.label ?? state}` },
                    },
                    { onSuccess: refresh },
                ),
        );

    const refreshMetadata = (idp: IOrganizationIdentityProvider) =>
        confirmAndRun(
            `Refresh ${idp.alias}'s metadata?`,
            "Keycloak re-reads the partner's metadata from the stored source and updates the identity provider's config.",
            () =>
                mutate(
                    {
                        url: `${base}/${idp.alias}/refresh-metadata/`,
                        method: "post",
                        values: {},
                        successNotification: { type: "success", message: "Metadata refreshed" },
                    },
                    { onSuccess: refresh },
                ),
        );

    const remove = (idp: IOrganizationIdentityProvider) =>
        confirmAndRun(
            `Delete ${idp.alias}?`,
            "This deletes the identity provider from Keycloak, and with it every user's link to it. Nobody can sign in through it afterwards, and if it is created again, everyone who signed in through it before has to link their account again on their next login. The configuration cannot be recovered. To rotate a secret, point at new metadata or fix a mapping, edit it instead.",
            () =>
                mutate(
                    {
                        url: `${base}/${idp.alias}/`,
                        method: "delete",
                        values: {},
                        successNotification: { type: "success", message: `${idp.alias} deleted` },
                    },
                    { onSuccess: refresh },
                ),
        );

    return (
        <Card
            title="Identity providers"
            extra={
                <Button
                    icon={<PlusOutlined />}
                    onClick={() => go({ to: `/b2b_organizations/show/${organization.org_key}/identity-providers/create` })}
                >
                    Add identity provider
                </Button>
            }
        >
            <Table<IOrganizationIdentityProvider>
                dataSource={organization.identity_providers}
                rowKey="alias"
                pagination={false}
                locale={{ emptyText: "No identity provider. That is fine for an organization without SSO." }}
                expandable={{ expandedRowRender: (idp) => <ServiceProviderDetails idp={idp} /> }}
            >
                <Table.Column dataIndex="alias" title="Alias" />
                <Table.Column dataIndex="display_name" title="Display name" />
                <Table.Column<IOrganizationIdentityProvider>
                    title="Protocol"
                    render={(_, idp) => idp.protocol.toUpperCase()}
                />
                <Table.Column<IOrganizationIdentityProvider>
                    title="State"
                    render={(_, idp) => {
                        const state = idpState(idp.lifecycle_state);
                        return (
                            <Space wrap>
                                <Tag color={state?.color}>{state?.label ?? idp.lifecycle_state}</Tag>
                                {idp.pulumi_managed && <Tag color="purple">Managed by Pulumi</Tag>}
                            </Space>
                        );
                    }}
                />
                <Table.Column<IOrganizationIdentityProvider>
                    title="Actions"
                    render={(_, idp) =>
                        // The API refuses changes to these until the IdP is out of Pulumi state:
                        // the next pulumi up would revert them, and a refresh can drop settings
                        // Pulumi chose on purpose.
                        idp.pulumi_managed ? (
                            <Typography.Text type="secondary">Change in ol-infrastructure</Typography.Text>
                        ) : (
                            <Space>
                                <Dropdown
                                    disabled={isLoading || !IDP_ALLOWED_TRANSITIONS[idp.lifecycle_state]}
                                    menu={{
                                        items: (IDP_ALLOWED_TRANSITIONS[idp.lifecycle_state] ?? []).map((state) => ({
                                            key: state,
                                            label: idpState(state)?.label ?? state,
                                        })),
                                        onClick: ({ key }) => transition(idp, key as IdpLifecycleState),
                                    }}
                                >
                                    <Button size="small">
                                        Move to <DownOutlined />
                                    </Button>
                                </Dropdown>
                                <Button size="small" icon={<ReloadOutlined />} disabled={isLoading} onClick={() => refreshMetadata(idp)}>
                                    Refresh metadata
                                </Button>
                                <Button
                                    size="small"
                                    icon={<EditOutlined />}
                                    disabled={isLoading}
                                    onClick={() =>
                                        go({ to: `/b2b_organizations/show/${organization.org_key}/identity-providers/${idp.alias}/edit` })
                                    }
                                >
                                    Edit
                                </Button>
                                <Button
                                    size="small"
                                    danger
                                    icon={<DeleteOutlined />}
                                    aria-label={`Delete identity provider ${idp.alias}`}
                                    disabled={isLoading}
                                    onClick={() => remove(idp)}
                                />
                            </Space>
                        )
                    }
                />
            </Table>
        </Card>
    );
};
