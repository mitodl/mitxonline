// @flow
import React from "react"
import { assert, expect } from "chai"
import { mount } from "enzyme"

import ApplyCouponForm from "./ApplyCouponForm"
import { Formik } from "formik"

describe("ApplyCouponForm", () => {
  const discounts = []

  const renderForm = (props = {}) =>
    mount(
      <Formik initialValues={{ couponCode: "" }} onSubmit={() => {}}>
        <ApplyCouponForm discounts={discounts} {...props} />
      </Formik>
    )

  it("renders the error if couponCode has an error", () => {
    const wrapper = mount(
      <Formik
        initialValues={{ couponCode: "" }}
        initialErrors={{ couponCode: "Invalid code" }}
        initialTouched={{ couponCode: true }}
        onSubmit={() => {}}
      >
        <ApplyCouponForm discounts={discounts} />
      </Formik>
    )

    expect(wrapper.find("div#couponCodeError").text()).to.equal("Invalid code")
    assert.equal(wrapper.find("input#couponCode").prop("aria-invalid"), "true")
    // The error must render outside the input/Apply row, or it misaligns Apply
    assert.isFalse(
      wrapper
        .find(".coupon-form > .d-flex")
        .find("div#couponCodeError")
        .exists()
    )
  })

  it("doesn't mark the field invalid without an error", () => {
    const wrapper = renderForm()
    assert.isNull(wrapper.find("input#couponCode").prop("aria-invalid"))
    assert.isFalse(wrapper.find("div#couponCodeError").exists())
  })

  it("doesn't mark the field invalid before it is touched", () => {
    // ErrorMessage waits for touched; aria-invalid must agree with it
    const wrapper = mount(
      <Formik
        initialValues={{ couponCode: "" }}
        initialErrors={{ couponCode: "Invalid code" }}
        onSubmit={() => {}}
      >
        <ApplyCouponForm discounts={discounts} />
      </Formik>
    )
    assert.isNull(wrapper.find("input#couponCode").prop("aria-invalid"))
    assert.isFalse(wrapper.find("div#couponCodeError").exists())
  })

  it("does not render the overwrite warning text when there aren't discounts", () => {
    const wrapper = renderForm()
    assert.ok(!wrapper.find("div#codeApplicationWarning").exists())
  })

  it("renders the overwrite warning text if there's a discount applied already", () => {
    const wrapper = renderForm({ discounts: ["some-discount"] })
    assert.ok(wrapper.find("div#codeApplicationWarning").exists())
  })
})
