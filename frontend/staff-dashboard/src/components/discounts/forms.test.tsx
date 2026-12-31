import { expect, jest, test } from "@jest/globals";
import { Form } from "antd";
import { render } from "react-dom";
import { act } from "react-dom/test-utils";

import { BulkDiscountForm } from "./bulk_discounts";
import { DiscountForm } from "./discounts";

jest.mock("./products", () => ({ Products: () => null }));
jest.mock("./user-assignments", () => ({ UserAssignments: () => null }));

// jsdom doesn't have matchMedia, which antd needs.
window.matchMedia = (() => ({ matches: false, addListener: () => {}, removeListener: () => {} })) as any;

// Fills in the form, submits it and returns what it sends. Runs in America/New_York.
const submit = async (DateForm: any, typed: object, loaded?: object) => {
  const onFinish = jest.fn();
  let form: any;
  const Page = () => {
    [form] = Form.useForm();
    return <DateForm formProps={{ form, onFinish, initialValues: loaded }} />;
  };
  const root = document.body.appendChild(document.createElement("div"));
  await act(async () => {
    render(<Page />, root);
  });
  await act(async () => {
    form.setFieldsValue(typed);
  });
  await act(async () => {
    form.submit();
  });
  root.remove();
  expect(onFinish).toHaveBeenCalledTimes(1);
  return onFinish.mock.calls[0][0];
};

test("editing a discount keeps an untouched date and converts a changed one", async () => {
  const loaded = { activation_date: "2027-01-02T03:04:05.123456Z", expiration_date: "2027-07-02T03:04:00Z" };
  expect(await submit(DiscountForm, { amount: 5, expiration_date: "2027-07-04T10:15" }, loaded)).toMatchObject({
    amount: 5,
    activation_date: "2027-01-02T03:04:05.123456Z",
    expiration_date: "2027-07-04T14:15:00.000Z",
  });
});

test("bulk create converts dates and omits an empty one", async () => {
  const sent = await submit(BulkDiscountForm, {
    prefix: "A",
    count: 2,
    redemption_type: "one-time",
    discount_type: "percent-off",
    amount: 5,
    payment_type: "staff",
    activates: "2027-01-02T10:15",
  });
  expect(sent).toMatchObject({ activates: "2027-01-02T15:15:00.000Z", expires: undefined });
});
