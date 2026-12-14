// @flow
import React from "react"
import { assert } from "chai"
import sinon from "sinon"
import { mount } from "enzyme"

import CartPage, {
  CartPage as InnerCartPage,
  mapPropsToConfig
} from "./CartPage"
import IntegrationTestHelper from "../../../util/integration_test_helper"

describe("CartPage", () => {
  let helper, renderPage

  const anonymousUser = {
    id:               null,
    username:         "",
    email:            null,
    legal_address:    null,
    user_profile:     null,
    is_anonymous:     true,
    is_authenticated: false,
    is_staff:         false,
    is_superuser:     false,
    grants:           [],
    is_active:        false
  }

  const loggedInUser = {
    ...anonymousUser,
    id:               1,
    username:         "test",
    email:            "test@example.com",
    is_anonymous:     false,
    is_authenticated: true,
    is_active:        true
  }

  const cartItem = {
    product: {
      id:                 1,
      price:              "100.00",
      description:        "test product",
      purchasable_object: {
        course: {
          page: {
            financial_assistance_form_url: "https://example.com/fa"
          }
        }
      }
    }
  }

  beforeEach(() => {
    helper = new IntegrationTestHelper()

    renderPage = helper.configureShallowRenderer(CartPage, InnerCartPage, {
      entities: {
        cartItems:       [cartItem],
        totalPrice:      100,
        discountedPrice: 100,
        discounts:       [],
        currentUser:     loggedInUser
      },
      queries: {
        cartItems: {
          isPending: false
        }
      }
    })
  })

  afterEach(() => {
    helper.cleanup()
  })

  it("shows the financial assistance offer link when the user is authenticated", async () => {
    const { inner } = await renderPage()
    assert.isOk(inner.instance().renderFinancialAssistanceOffer())
  })

  it("suppresses the financial assistance offer link when the user is logged out", async () => {
    const { inner } = await renderPage({
      entities: { currentUser: anonymousUser }
    })
    assert.isNull(inner.instance().renderFinancialAssistanceOffer())
  })

  it("passes isAuthenticated=true down to OrderSummaryCard when logged in", async () => {
    const { inner } = await renderPage()
    const summaryCard = inner.find("OrderSummaryCard")
    assert.isTrue(summaryCard.prop("isAuthenticated"))
  })

  it("passes isAuthenticated=false down to OrderSummaryCard when logged out", async () => {
    const { inner } = await renderPage({
      entities: { currentUser: anonymousUser }
    })
    const summaryCard = inner.find("OrderSummaryCard")
    assert.isFalse(summaryCard.prop("isAuthenticated"))
  })

  describe("compliance info gate", () => {
    let originalLocation

    const incompleteUser = {
      ...loggedInUser,
      legal_address: {
        country:          "US",
        state:            "US-MA",
        first_name:       "Test",
        last_name:        "User",
        street_address_1: "",
        city:             "",
        postal_code:      ""
      },
      user_profile:              { year_of_birth: 1990 },
      compliance_missing_fields: ["city", "postal_code", "street_address_1"]
    }

    beforeEach(() => {
      originalLocation = Object.getOwnPropertyDescriptor(window, "location")
      Object.defineProperty(window, "location", {
        writable:     true,
        configurable: true,
        value:        { href: "" }
      })
    })

    afterEach(() => {
      // $FlowFixMe - originalLocation is always defined for window.location
      Object.defineProperty(window, "location", originalLocation)
    })

    it("only loads countries when the profile modal may be needed", () => {
      const queryKeys = currentUser =>
        mapPropsToConfig({ currentUser }).map(config => config.queryKey)

      assert.include(queryKeys(incompleteUser), "countries")
      assert.notInclude(queryKeys(loggedInUser), "countries")
    })

    it("loads countries when checkout sent the learner back with fields to fix", () => {
      const queryKeys = mapPropsToConfig({
        currentUser: loggedInUser,
        location:    { search: "?profile_incomplete=state" }
      }).map(config => config.queryKey)

      assert.include(queryKeys, "countries")
    })

    it("opens the dialog on the fields checkout rejected", async () => {
      const { inner } = await renderPage(
        {},
        { location: { search: "?profile_incomplete=last_name,postal_code" } }
      )
      inner.update()

      assert.isTrue(inner.find("Modal").prop("isOpen"))
      assert.deepEqual(
        inner.find("AddlProfileFieldsForm").prop("rejectedFields"),
        ["last_name", "postal_code"]
      )
      assert.include(
        inner.find("ModalBody").find("p").text(),
        "We couldn't verify some of your details."
      )
    })

    it("goes straight to checkout when nothing is missing", async () => {
      const { inner } = await renderPage()
      inner.find("OrderSummaryCard").prop("onCheckout")("/checkout/to_payment")

      assert.equal(window.location, "/checkout/to_payment")
      assert.isFalse(inner.find("Modal").prop("isOpen"))
    })

    it("asks for the missing profile fields before checkout", async () => {
      const { inner } = await renderPage({
        entities: { currentUser: incompleteUser }
      })
      inner.find("OrderSummaryCard").prop("onCheckout")("/checkout/to_payment")
      inner.update()

      assert.notEqual(window.location, "/checkout/to_payment")
      assert.isTrue(inner.find("Modal").prop("isOpen"))
      assert.isTrue(
        inner.find("AddlProfileFieldsForm").prop("requireComplianceFields")
      )
    })

    it("saves the legal address and then continues to checkout", async () => {
      const { inner } = await renderPage({
        entities: { currentUser: incompleteUser }
      })
      inner.find("OrderSummaryCard").prop("onCheckout")("/checkout/to_payment")
      const legalAddress = {
        ...incompleteUser.legal_address,
        street_address_1: "1 Main St",
        city:             "Cambridge",
        postal_code:      "02139"
      }
      const setSubmitting = sinon.stub()

      await inner.instance().saveProfile(
        {
          legal_address: legalAddress,
          user_profile:  { year_of_birth: 1990 }
        },
        { setSubmitting }
      )

      sinon.assert.calledWith(
        helper.handleRequestStub,
        "/api/v0/users/me",
        "PATCH",
        sinon.match({ body: { legal_address: legalAddress } })
      )
      const { body } = helper.handleRequestStub.lastCall.args[2]
      assert.notProperty(body, "user_profile")
      assert.equal(window.location, "/checkout/to_payment")
      sinon.assert.calledWith(setSubmitting, false)
    })

    it("clears a state left over for a country without a state list", async () => {
      const { inner } = await renderPage({
        entities: { currentUser: incompleteUser }
      })
      inner.find("OrderSummaryCard").prop("onCheckout")("/checkout/to_payment")
      inner.setProps({
        countries: [{ code: "GB", name: "United Kingdom", states: [] }]
      })
      const legalAddress = {
        ...incompleteUser.legal_address,
        country: "GB",
        state:   "US-MA"
      }

      await inner.instance().saveProfile(
        {
          legal_address: legalAddress,
          user_profile:  { year_of_birth: 1990 }
        },
        { setSubmitting: sinon.stub() }
      )

      const { body } = helper.handleRequestStub.lastCall.args[2]
      assert.equal(body.legal_address.country, "GB")
      assert.equal(body.legal_address.state, "")
    })

    it("sends year of birth when the form changed it", async () => {
      const { inner } = await renderPage({
        entities: { currentUser: incompleteUser }
      })
      inner.find("OrderSummaryCard").prop("onCheckout")("/checkout/to_payment")

      await inner.instance().saveProfile(
        {
          legal_address: incompleteUser.legal_address,
          user_profile:  { year_of_birth: "1985" }
        },
        { setSubmitting: sinon.stub(), setErrors: sinon.stub() }
      )

      const { body } = helper.handleRequestStub.lastCall.args[2]
      assert.deepEqual(body.user_profile, { year_of_birth: "1985" })
    })

    it("shows the server's field errors when the save is rejected", async () => {
      const fieldErrors = {
        legal_address: {
          city: ["Ensure this field has no more than 255 characters."]
        }
      }
      helper.handleRequestStub
        .withArgs("/api/v0/users/me", "PATCH")
        .returns({ status: 400, body: { errors: fieldErrors } })
      const { inner } = await renderPage({
        entities: { currentUser: incompleteUser }
      })
      inner.find("OrderSummaryCard").prop("onCheckout")("/checkout/to_payment")
      const setErrors = sinon.stub()

      await inner.instance().saveProfile(
        {
          legal_address: incompleteUser.legal_address,
          user_profile:  { year_of_birth: 1990 }
        },
        { setSubmitting: sinon.stub(), setErrors }
      )

      sinon.assert.calledWith(setErrors, fieldErrors)
      assert.notEqual(window.location, "/checkout/to_payment")
    })
  })

  describe("addDiscount", () => {
    const callAddDiscount = async (code, resp) => {
      const page = {
        props: {
          applyDiscountCode: sinon.stub().resolves(resp),
          forceRequest:      sinon.stub()
        },
        setState: sinon.stub()
      }
      const setErrors = sinon.stub()
      const result = await InnerCartPage.prototype.addDiscount.call(
        page,
        { couponCode: code },
        { setErrors }
      )
      return { result, setErrors, page }
    }

    it("returns true and refetches the cart when the code applies", async () => {
      const { result, setErrors, page } = await callAddDiscount(" GOOD ", {
        status: 200
      })
      assert.isTrue(result)
      sinon.assert.calledWith(page.props.applyDiscountCode, "GOOD")
      sinon.assert.calledOnce(page.props.forceRequest)
      sinon.assert.notCalled(setErrors)
    })

    it("returns false and sets the field error when the code is rejected", async () => {
      const { result, setErrors, page } = await callAddDiscount("BAD", {
        status: 404
      })
      assert.isFalse(result)
      sinon.assert.notCalled(page.props.forceRequest)
      sinon.assert.calledWith(setErrors, {
        couponCode: "Discount code BAD is invalid."
      })
    })

    it("doesn't call the code invalid when the request fails for another reason", async () => {
      const { result, setErrors } = await callAddDiscount("GOOD", {
        status: 406
      })
      assert.isFalse(result)
      sinon.assert.calledWith(setErrors, {
        couponCode: "We couldn't apply that code right now. Please try again."
      })
    })

    it("returns false without calling the API for a blank code", async () => {
      const { result, page } = await callAddDiscount("  ", { status: 200 })
      assert.isFalse(result)
      sinon.assert.notCalled(page.props.applyDiscountCode)
    })
  })

  // Real CartPage state and real Formik, rendering only the order summary
  class CouponHarness extends InnerCartPage {
    render() {
      return this.renderOrderSummaryCard()
    }
  }

  const submitCouponThroughForm = async (code, status) => {
    const applyDiscountCode = sinon.stub().resolves({ status })
    const wrapper = mount(
      // $FlowFixMe: the harness renders only the order summary, so it needs only these props
      <CouponHarness
        {...{
          totalPrice:      100,
          discountedPrice: 100,
          discounts:       [],
          currentUser:     loggedInUser,
          applyDiscountCode,
          forceRequest:    sinon.stub()
        }}
      />
    )

    wrapper
      .find("input#couponCode")
      .simulate("change", { target: { name: "couponCode", value: code } })
    wrapper.find("form").simulate("submit")
    // Let Formik's async submit and the API call settle
    await new Promise(resolve => setTimeout(resolve, 0))
    wrapper.update()
    sinon.assert.calledWith(applyDiscountCode, code)
    return wrapper
  }

  it("shows the error under the coupon field when the code is rejected", async () => {
    const wrapper = await submitCouponThroughForm("BAD", 404)
    assert.equal(
      wrapper.find("#couponCodeError").hostNodes().text(),
      "Discount code BAD is invalid."
    )
    assert.equal(wrapper.find("input#couponCode").prop("value"), "BAD")
    wrapper.unmount()
  })

  it("keeps the coupon error when the field loses focus", async () => {
    // Clicking Place Order blurs the field first; dropping the error there
    // moves the button out from under the click.
    const wrapper = await submitCouponThroughForm("BAD", 404)
    wrapper.find("input#couponCode").simulate("blur")
    await new Promise(resolve => setTimeout(resolve, 0))
    wrapper.update()
    assert.equal(
      wrapper.find("#couponCodeError").hostNodes().text(),
      "Discount code BAD is invalid."
    )
    wrapper.unmount()
  })

  it("empties the coupon field as soon as a code applies", async () => {
    // The cart refetch is stubbed, so this checks the field before it lands
    const wrapper = await submitCouponThroughForm("GOOD", 200)
    assert.equal(wrapper.find("input#couponCode").prop("value"), "")
    assert.equal(wrapper.find("#couponCodeError").hostNodes().length, 0)
    wrapper.unmount()
  })
})
