import { Form, Input } from "antd";
import dayjs from "dayjs";

type ApiDate = string | null | undefined;

// The API stores UTC, while datetime-local inputs hold the browser's local time.
// They drop zero seconds once edited, so do the same to recognize a restored date.
export const toInputDate = (date: ApiDate) =>
  date ? dayjs(date).format("YYYY-MM-DDTHH:mm:ss").replace(/:00$/, "") : "";

export const toApiDate = (input: ApiDate, loaded?: ApiDate) => {
  if (!input) {
    // Null clears a saved date. The bulk endpoint rejects null, so omit the rest.
    return loaded ? null : undefined;
  }
  // The input can't hold fractions of a second, or tell apart the two passes
  // through the hour repeated when clocks go back. Keep an untouched date as is.
  return input === toInputDate(loaded) ? loaded : new Date(input).toISOString();
};

// A half-filled datetime-local input reads as empty, so without this check
// saving would silently drop the date.
const completeDateRule = {
  validator: async (rule: any, value?: string) => {
    const input = document.getElementById(rule.field) as HTMLInputElement | null;
    if (input?.validity.badInput) {
      throw new Error("Enter both the date and time, or clear the field.");
    }
    // Clocks going forward skip an hour, and Date moves a skipped time later.
    if (value && dayjs(new Date(value)).format("YYYY-MM-DDTHH:mm") !== value.slice(0, 16)) {
      throw new Error("This date and time doesn't exist in your timezone. Enter another one.");
    }
  },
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
      rules={[completeDateRule]}
      validateTrigger="onBlur"
      extra={`Your local time (${timezoneName(input === toInputDate(loaded) ? loaded : input)})`}
    >
      {/* Without a max, browsers accept six-digit years, which can't be saved. */}
      <Input type="datetime-local" max="9999-12-31T23:59:59" />
    </Form.Item>
  );
};
