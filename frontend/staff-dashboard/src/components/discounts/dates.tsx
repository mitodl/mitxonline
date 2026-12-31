import { Form, Input, InputRef } from "antd";
import dayjs from "dayjs";

type ApiDate = string | null | undefined;

// The API stores UTC, while datetime-local inputs hold the browser's local time.
// They drop zero seconds once edited, so do the same to recognize a restored date.
export const toInputDate = (date: ApiDate) =>
  date ? dayjs(date).format("YYYY-MM-DDTHH:mm:ss").replace(/:00$/, "") : "";

export const toApiDate = (input: ApiDate, loaded?: ApiDate) => {
  if (!input) {
    // Null clears a saved date. The bulk endpoint rejects null, so
    // omit a date that was never set.
    return loaded ? null : undefined;
  }
  // The input can't hold microseconds, or tell apart the two passes
  // through the hour repeated when clocks go back. Keep an untouched date as is.
  // A changed one in that hour means the first pass, which the label shows.
  return input === toInputDate(loaded) ? loaded : new Date(input).toISOString();
};

export const dateRule = (loaded?: ApiDate) => ({
  validator: async (rule: any, value?: string) => {
    const input = document.getElementById(rule.field) as HTMLInputElement | null;
    // A half-filled or impossible date (Feb 31) reads as empty, so without this
    // check saving would silently drop the date.
    if (input?.validity.badInput) {
      throw new Error("Enter a complete, valid date and time, or clear the field.");
    }
    if (!value || value === toInputDate(loaded)) {
      return;
    }
    if (input?.validity.rangeUnderflow || input?.validity.rangeOverflow) {
      throw new Error("This date is out of range. Check the year.");
    }
    // Clocks going forward skip an hour, and Date moves a skipped time later.
    if (dayjs(new Date(value)).format("YYYY-MM-DDTHH:mm") !== value.slice(0, 16)) {
      throw new Error("This date and time doesn't exist in your timezone. Enter another one.");
    }
  },
});

// React updates the value attribute after each edit, and Firefox then blanks a
// half-filled field, which would save as no date. The attribute isn't needed.
const keepHalfFilledDate = (ref: InputRef | null) => {
  if (ref?.input) {
    Object.defineProperty(ref.input, "defaultValue", { configurable: true, get: () => "", set: () => {} });
  }
};

// Named for the entered date, since daylight saving changes it (EST or EDT).
const timezoneName = (input: ApiDate) =>
  (input ? new Date(input) : new Date()).toLocaleTimeString("en-US", { timeZoneName: "short" }).split(" ").pop();

export const DateFormItem = ({ label, name, loaded }: { label: string; name: string; loaded?: ApiDate }) => {
  const input = Form.useWatch(name);

  return (
    <Form.Item
      label={label}
      name={name}
      rules={[dateRule(loaded)]}
      validateTrigger="onBlur"
      extra={`Your local time (${timezoneName(input === toInputDate(loaded) ? loaded : input)})`}
    >
      {/* The min catches a year typed as 27, which means year 27. The API can't store
          years past 9999, and converting to UTC can add half a day. */}
      <Input ref={keepHalfFilledDate} type="datetime-local" min="2000-01-01T00:00" max="9999-12-30T23:59:59" />
    </Form.Item>
  );
};
