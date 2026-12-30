import { Form, Input, InputNumber, Select, DatePicker } from "antd";

import { DateFormItem, toApiDate, toInputDate } from "./dates";
import { Products } from "./products";
import { UserAssignments } from "./user-assignments";

interface IDiscountFormProps {
  formProps: any;
}

export const DiscountForm = (props: IDiscountFormProps) => {
  const { formProps } = props;

  const loaded = formProps.initialValues;

  return (<>
    <Form
        {...formProps}
        initialValues={loaded && {
            ...loaded,
            activation_date: toInputDate(loaded.activation_date),
            expiration_date: toInputDate(loaded.expiration_date),
        }}
        onFinish={(values: any) => formProps.onFinish({
            ...values,
            activation_date: toApiDate(values.activation_date, loaded?.activation_date),
            expiration_date: toApiDate(values.expiration_date, loaded?.expiration_date),
        })}
        layout="vertical"
    >
        <Form.Item label="Discount Code" name="discount_code">
            <Input />
        </Form.Item>
        <Form.Item label="Redemption Type" name="redemption_type">
            <Select options={[
                { label: 'Unlimited', value: 'unlimited' },
                { label: 'One-Time', value: 'one-time' },
                { label: 'One Time Per User', value: 'one-time-per-user' },
            ]}></Select>
        </Form.Item>
        <Form.Item noStyle shouldUpdate={(prev, cur) => prev.redemption_type !== cur.redemption_type}>
        {({ getFieldValue }) => getFieldValue('redemption_type') === 'unlimited' ? (
            <Form.Item label="Maximum Redemptions" name="max_redemptions">
                <InputNumber precision={0} min={0} />
            </Form.Item>
        ) : null}
        </Form.Item>
        <Form.Item label="Discount Type" name="discount_type">
            <Select options={[
                { label: 'Percent Off', value: 'percent-off' },
                { label: 'Dollars Off', value: 'dollars-off' },
                { label: 'Fixed Price', value: 'fixed-price' },
            ]}></Select>
        </Form.Item>
        <Form.Item label="Amount" name="amount">
            <InputNumber precision={2} />
        </Form.Item>
        <Form.Item label="Payment Type" name="payment_type">
            <Select options={[
                { label: 'marketing', value: 'marketing' },
                { label: 'sales', value: 'sales' },
                { label: 'financial-assistance', value: 'financial-assistance' },
                { label: 'customer-support', value: 'customer-support' },
                { label: 'staff', value: 'staff' },
                { label: 'legacy', value: 'legacy' }
            ]}></Select>
        </Form.Item>
        <DateFormItem label="Activation Date" name="activation_date" loaded={loaded?.activation_date} />

        <DateFormItem label="Expiration Date" name="expiration_date" loaded={loaded?.expiration_date} />
    </Form>

    {formProps.initialValues ? <Products record={formProps.initialValues} isManagement={true}></Products> : null}

    {formProps.initialValues ? <UserAssignments record={formProps.initialValues} isManagement={true}></UserAssignments> : null}
  </>);
};
