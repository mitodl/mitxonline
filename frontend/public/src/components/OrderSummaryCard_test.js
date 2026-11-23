// @flow
import React from "react"
import sinon from "sinon"
import { shallow } from "enzyme"
import { assert } from "chai"

import { OrderSummaryCard } from "./OrderSummaryCard"
import ApplyCouponForm from "./forms/ApplyCouponForm"

describe("OrderSummaryCard", () => {
  let sandbox

  const baseProps = {
    totalPrice:      100,
    orderFulfilled:  false,
    discountedPrice: 100,
    discounts:       [],
    refunds:         []
  }

  beforeEach(() => {
    sandbox = sinon.createSandbox()
  })

  afterEach(() => {
    sandbox.restore()
  })

  it("shows a paid-amount-off coupon as the gap between the basket prices", () => {
    const wrapper = shallow(
      <OrderSummaryCard
        {...baseProps}
        totalPrice={899}
        discountedPrice={799}
        discounts={[
          {
            id:            1,
            amount:        0,
            discount_code: "bought-child",
            discount_type: "paid-amount-off",
            payment_type:  "sales"
          }
        ]}
        isAuthenticated={true}
      />
    )

    assert.include(wrapper.text(), "-$100.00")
  })

  it("shows each tax and a total that includes it", () => {
    const wrapper = shallow(
      <OrderSummaryCard
        {...baseProps}
        taxes={[{ tax_rate_name: "VAT", rate: "18.0000", tax_amount: "18.00" }]}
        grandTotal="118.00"
        isAuthenticated={true}
      />
    )

    const taxRow = wrapper.find(".order-summary-tax")
    assert.equal(taxRow.length, 1)
    assert.include(taxRow.text(), "VAT (18%)")
    assert.include(taxRow.text(), "$18.00")
    assert.include(wrapper.find("h5").at(1).text(), "$118.00")
  })

  it("shows no tax row, and the discounted price as the total, without tax", () => {
    const wrapper = shallow(
      <OrderSummaryCard
        {...baseProps}
        discountedPrice={80}
        taxes={[]}
        grandTotal="80.00"
        isAuthenticated={true}
      />
    )

    assert.isFalse(wrapper.find(".order-summary-tax").exists())
    assert.include(wrapper.find("h5").at(1).text(), "$80.00")
  })

  it("does not render the coupon form when logged out", () => {
    const wrapper = shallow(
      <OrderSummaryCard {...baseProps} isAuthenticated={false} />
    )
    assert.isFalse(wrapper.find(ApplyCouponForm).exists())
  })

  it("renders the coupon form when logged in", () => {
    const wrapper = shallow(
      <OrderSummaryCard {...baseProps} isAuthenticated={true} />
    )
    assert.isTrue(wrapper.find(ApplyCouponForm).exists())
  })

  it("still hides the coupon form when logged in but the order is fulfilled", () => {
    const wrapper = shallow(
      <OrderSummaryCard
        {...baseProps}
        orderFulfilled={true}
        isAuthenticated={true}
      />
    )
    assert.isFalse(wrapper.find(ApplyCouponForm).exists())
  })

  it("returns the anonymous checkout url when logged out", () => {
    const wrapper = shallow(
      <OrderSummaryCard {...baseProps} isAuthenticated={false} />
    )
    assert.equal(wrapper.instance().getCheckoutUrl(), "/checkout/anonymous/")
  })

  it("returns the authenticated checkout url when logged in", () => {
    const wrapper = shallow(
      <OrderSummaryCard {...baseProps} isAuthenticated={true} />
    )
    assert.equal(wrapper.instance().getCheckoutUrl(), "/checkout/to_payment")
  })

  it("redirects to the anonymous checkout url when placing an order while logged out", async () => {
    const originalDescriptor = Object.getOwnPropertyDescriptor(
      window,
      "location"
    )
    Object.defineProperty(window, "location", {
      writable:     true,
      configurable: true,
      value:        { href: "" }
    })

    try {
      const wrapper = shallow(
        <OrderSummaryCard {...baseProps} isAuthenticated={false} />
      )
      await wrapper.instance().handlePlaceOrder()

      assert.equal(window.location, "/checkout/anonymous/")
    } finally {
      // $FlowFixMe - originalDescriptor is always defined for window.location
      Object.defineProperty(window, "location", originalDescriptor)
    }
  })

  it("hands the checkout url to onCheckout instead of redirecting when given", async () => {
    const onCheckout = sandbox.stub()
    const wrapper = shallow(
      <OrderSummaryCard
        {...baseProps}
        isAuthenticated={true}
        onCheckout={onCheckout}
      />
    )
    await wrapper.instance().handlePlaceOrder()

    sinon.assert.calledOnce(onCheckout)
    sinon.assert.calledWithExactly(onCheckout, "/checkout/to_payment")
  })

  describe("coupon submit", () => {
    const submitCoupon = async (applied, submittingPlaceOrder) => {
      const addDiscount = sandbox.stub().resolves(applied)
      const onCheckout = sandbox.stub()
      const wrapper = shallow(
        <OrderSummaryCard
          {...baseProps}
          isAuthenticated={true}
          addDiscount={addDiscount}
          onCheckout={onCheckout}
        />
      )
      const clearCouponField = sandbox.stub(
        wrapper.instance(),
        "clearCouponField"
      )
      wrapper.setState({ submittingPlaceOrder })
      const helpers = { setErrors: sandbox.stub() }
      await wrapper.find("Formik").prop("onSubmit")(
        { couponCode: "CODE" },
        helpers
      )
      sinon.assert.calledWith(addDiscount, { couponCode: "CODE" }, helpers)
      return { wrapper, clearCouponField, onCheckout }
    }

    it("ignores a second submit while a coupon request is out", async () => {
      // Apply code A, then Place Order with code B before A answers: A's
      // success must not send B's order to checkout.
      let resolveFirst = (applied: boolean) => {} // eslint-disable-line no-unused-vars
      const addDiscount = sandbox.stub()
      addDiscount.onFirstCall().returns(
        new Promise(resolve => {
          resolveFirst = resolve
        })
      )
      addDiscount.resolves(true)
      const onCheckout = sandbox.stub()
      const wrapper = shallow(
        <OrderSummaryCard
          {...baseProps}
          isAuthenticated={true}
          addDiscount={addDiscount}
          onCheckout={onCheckout}
        />
      )
      sandbox.stub(wrapper.instance(), "clearCouponField")
      const submitForm = sandbox.stub()
      wrapper.instance().formikRef = {
        current: { values: { couponCode: "B" }, submitForm }
      }
      const onSubmit = wrapper.find("Formik").prop("onSubmit")
      const first = onSubmit({ couponCode: "A" }, {})

      await wrapper.instance().handlePlaceOrder()
      await onSubmit({ couponCode: "B" }, {})
      sinon.assert.notCalled(submitForm)
      sinon.assert.calledOnce(addDiscount)

      resolveFirst(true)
      await first
      sinon.assert.notCalled(onCheckout)
      assert.isFalse(wrapper.instance().couponSubmitPending)
    })

    it("resets the Place Order flag without an addDiscount handler", async () => {
      const wrapper = shallow(
        <OrderSummaryCard {...baseProps} isAuthenticated={true} />
      )
      wrapper.setState({ submittingPlaceOrder: true })
      await wrapper.find("Formik").prop("onSubmit")({ couponCode: "X" }, {})
      assert.isFalse(wrapper.state("submittingPlaceOrder"))
    })

    it("keeps the field and its error when the code is rejected", async () => {
      const { clearCouponField, onCheckout } = await submitCoupon(false, false)
      sinon.assert.notCalled(clearCouponField)
      sinon.assert.notCalled(onCheckout)
    })

    it("does not go to checkout from Place Order when the code is rejected", async () => {
      const { wrapper, clearCouponField, onCheckout } = await submitCoupon(
        false,
        true
      )
      sinon.assert.notCalled(clearCouponField)
      sinon.assert.notCalled(onCheckout)
      assert.isFalse(wrapper.state("submittingPlaceOrder"))
    })

    it("clears the field when the code is applied", async () => {
      const { clearCouponField, onCheckout } = await submitCoupon(true, false)
      sinon.assert.calledOnce(clearCouponField)
      sinon.assert.notCalled(onCheckout)
    })

    it("goes to checkout from Place Order when the code is applied", async () => {
      const { clearCouponField, onCheckout } = await submitCoupon(true, true)
      sinon.assert.calledOnce(clearCouponField)
      sinon.assert.calledOnce(onCheckout)
      sinon.assert.calledWithExactly(onCheckout, "/checkout/to_payment")
    })
  })
})
