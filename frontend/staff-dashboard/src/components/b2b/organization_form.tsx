import React from "react";
import { AutoComplete, Form, FormProps, Input, Select } from "antd";

const COMMON_ORG_KEY_PREFIXES = ["UAI_", "B2B_"].map((value) => ({ value }));

// Mirrors ORG_KEY_PATTERN in b2b/constants.py: both values end up in every
// contract run's course key.
const ORG_KEY_RULE = {
    pattern: /^[A-Za-z0-9_.-]+$/,
    message: "Use only letters, digits, underscores, hyphens and periods.",
};

interface IOrganizationFormProps {
    formProps: FormProps;
    creating: boolean;
    // True once course runs have been added to the organization's contracts.
    prefixLocked?: boolean;
}

const PREFIX_HELP =
    "Prepended to the org key in courseware IDs. UAI_ runs are flagged as UAI in HubSpot. Leave blank for no prefix.";

const prefixHelp = (creating: boolean, prefixLocked: boolean) => {
    if (prefixLocked) {
        return "Course runs have already been added to this organization's contracts, so the prefix can no longer change.";
    }
    if (creating) {
        return PREFIX_HELP;
    }
    return `${PREFIX_HELP} It can be corrected until course runs are added to the organization's contracts.`;
};

export const OrganizationForm: React.FC<IOrganizationFormProps> = ({ formProps, creating, prefixLocked = false }) => (
    <Form {...formProps} layout="vertical">
        <Form.Item label="Name" name="name" rules={[{ required: true }]}>
            <Input />
        </Form.Item>
        {/* org_key is only sent on create: the update endpoint rejects it. */}
        {creating && (
            <Form.Item
                label="Org key"
                name="org_key"
                rules={[{ required: true, max: 30 }, ORG_KEY_RULE]}
                extra="Part of every courseware ID for this organization, and the Keycloak organization's alias, so it cannot change after the organization is created."
            >
                <Input />
            </Form.Item>
        )}
        <Form.Item
            label="Org key prefix"
            name="org_key_prefix"
            rules={[{ max: 30 }, ORG_KEY_RULE]}
            extra={prefixHelp(creating, prefixLocked)}
        >
            <AutoComplete options={COMMON_ORG_KEY_PREFIXES} placeholder="No prefix" allowClear disabled={prefixLocked} />
        </Form.Item>
        <Form.Item
            label="Email domains"
            name="domains"
            extra="Written to the Keycloak organization as verified domains. Nothing checks that the partner owns them, so confirm with the partner first."
        >
            <Select mode="tags" tokenSeparators={[",", " "]} placeholder="example.edu" open={false} />
        </Form.Item>
        <Form.Item label="Post-login redirect URL" name="redirect_url" rules={[{ type: "url" }]}>
            <Input placeholder="https://learn.mit.edu/dashboard/organization/..." />
        </Form.Item>
        <Form.Item label="Description" name="description">
            <Input.TextArea rows={3} />
        </Form.Item>
    </Form>
);
