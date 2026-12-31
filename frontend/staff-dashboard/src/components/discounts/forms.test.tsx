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
// antd measures a field that shows an error, and jsdom's CSS engine throws on
// the :focus-within rule in antd's styles.
window.getComputedStyle = (() => ({ marginBottom: "0px" })) as any;

// Fills in the form, submits it and returns what it sends, or undefined if it is
// blocked. Runs in America/New_York.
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
  return onFinish.mock.calls[0]?.[0];
};

test("editing a discount keeps an untouched date and converts a changed one", async () => {
  const loaded = { activation_date: "2027-01-02T03:04:05.123456Z", expiration_date: "2027-07-02T03:04:00Z" };
  expect(await submit(DiscountForm, { amount: 5, expiration_date: "2027-07-04T10:15" }, loaded)).toMatchObject({
    amount: 5,
    activation_date: "2027-01-02T03:04:05.123456Z",
    expiration_date: "2027-07-04T14:15:00.000Z",
  });
});

test("bulk create converts dates and omits empty ones", async () => {
  const typed = {
    prefix: "A",
    count: 2,
    redemption_type: "one-time",
    discount_type: "percent-off",
    amount: 5,
    payment_type: "staff",
  };
  expect(await submit(BulkDiscountForm, typed)).toMatchObject({ activates: undefined, expires: undefined });

  const dates = { activates: "2027-01-02T10:15", expires: "2027-07-02T10:15" };
  expect(await submit(BulkDiscountForm, { ...typed, ...dates })).toMatchObject({
    activates: "2027-01-02T15:15:00.000Z",
    expires: "2027-07-02T14:15:00.000Z",
  });
});

test.each([
  ["skipped by daylight saving", "2027-03-14T02:30"],
  ["with a mistyped year", "0027-03-04T09:15"],
  ["past year 9999 in UTC", "9999-12-31T23:00"],
])("a date %s blocks the save", async (_, expiration_date) => {
  expect(await submit(DiscountForm, { expiration_date })).toBeUndefined();
});

test("a saved date outside the range doesn't block other edits", async () => {
  const loaded = { activation_date: "1999-05-01T00:00:00Z", expiration_date: "9999-12-31T23:59:59Z" };
  expect(await submit(DiscountForm, { amount: 5 }, loaded)).toMatchObject({ amount: 5, ...loaded });
});

test("the label names the saved timezone in the repeated hour", async () => {
  const root = document.createElement("div");
  await act(async () => {
    render(<DiscountForm formProps={{ initialValues: { expiration_date: "2027-11-07T06:30:00Z" } }} />, root);
  });
  expect(root.textContent).toContain("Expiration DateYour local time (EST)");
});

test("emptying a date leaves the value attribute alone, or Firefox blanks a half-filled field", async () => {
  let form: any;
  const Page = () => {
    [form] = Form.useForm();
    return <DiscountForm formProps={{ form, initialValues: { expiration_date: "2027-01-02T15:15:00Z" } }} />;
  };
  const root = document.createElement("div");
  await act(async () => {
    render(<Page />, root);
  });
  await act(async () => {
    form.setFieldsValue({ expiration_date: "" });
  });
  const input = root.querySelector<HTMLInputElement>("#expiration_date")!;
  expect(input.value).toBe("");
  expect(input.getAttribute("value")).toBe("2027-01-02T10:15");
});
