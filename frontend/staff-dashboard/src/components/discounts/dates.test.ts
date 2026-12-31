import { expect, test } from "@jest/globals";

import { dateRule, toApiDate, toInputDate } from "./dates";

// Runs in America/New_York (set in package.json): 01:30 happens twice on
// 2027-11-07, first in EDT and then in EST, and 02:30 is skipped on 2027-03-14.

test.each([
  ["2027-01-02T10:15", "2027-01-02T15:15:00.000Z"],
  ["2027-07-02T10:15", "2027-07-02T14:15:00.000Z"],
])("saves local time %s as %s", (input, saved) => {
  expect(toApiDate(input)).toBe(saved);
});

test.each([
  "2027-01-02T03:04:00Z",
  "2027-01-02T03:04:05.123456Z",
  "2027-11-07T05:30:00Z",
  "2027-11-07T06:30:00Z",
])("keeps the saved date %s when it is untouched or typed back", (loaded) => {
  expect(toApiDate(toInputDate(loaded), loaded)).toBe(loaded);
});

test("shows a saved date the way an edited input reads", () => {
  expect(toInputDate("2027-01-02T03:04:00Z")).toBe("2027-01-01T22:04");
  expect(toInputDate(null)).toBe("");
});

test("clears a saved date with null and omits a date that was never set", () => {
  expect(toApiDate("", "2027-01-02T03:04:00Z")).toBeNull();
  expect(toApiDate("", null)).toBeUndefined();
  expect(toApiDate(undefined)).toBeUndefined();
});

test("rejects a time skipped by daylight saving", async () => {
  const { validator } = dateRule();
  await expect(validator({ field: "x" }, "2027-03-14T02:30")).rejects.toThrow("doesn't exist");
  await expect(validator({ field: "x" }, "2027-03-14T03:30")).resolves.toBeUndefined();
  await expect(validator({ field: "x" }, "2027-07-02T23:59:59")).resolves.toBeUndefined();
});

test("rejects a half-filled date, which reads as empty", async () => {
  const input = document.createElement("input");
  input.id = "half-filled";
  Object.defineProperty(input, "validity", { value: { badInput: true } });
  document.body.append(input);
  await expect(dateRule().validator({ field: "half-filled" }, "")).rejects.toThrow("complete, valid date");
});
