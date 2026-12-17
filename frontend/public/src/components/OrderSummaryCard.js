// @flow
import React from "react"
import { Formik, FormikProps } from "formik"
// $FlowFixMe
import { Button, Badge } from "reactstrap"
import { formatLocalePrice } from "../lib/util"
import ApplyCouponForm from "./forms/ApplyCouponForm"
import type { Discount, Refund, Tax } from "../flow/cartTypes"

type Props = {
  totalPrice: number,
  orderFulfilled: boolean,
  discountedPrice: number,
  discounts: Array<Discount>,
  taxes?: Array<Tax>,
  grandTotal?: ?(number | string),
  refunds: Array<Refund>,
  addDiscount?: Function,
  cardTitle?: string,
  isAuthenticated: boolean,
  onCheckout?: (checkoutUrl: string) => void
}

type FormValues = {
  couponCode: string
}

type State = {
  submittingPlaceOrder: boolean
}

export class OrderSummaryCard extends React.Component<Props, State> {
  formikRef: { current: null | FormikProps<FormValues> } = React.createRef()

  state = {
    submittingPlaceOrder: false
  }

  renderRefunds() {
    const { refunds } = this.props

    if (refunds === null || refunds.length === 0) {
      return null
    }

    const refundList = []

    for (let refund = 0; refund < refunds.length; refund++) {
      refundList.push(this.renderIndividualRefund(refunds[refund]))
    }

    return refundList
  }

  renderIndividualRefund(refund: Refund) {
    if (refund === null) {
      return null
    }

    const refundAmount = formatLocalePrice(Number(refund.amount))

    return (
      <div className="d-flex justify-content-between">
        <div className="flex-grow-1">
          <Badge className="bg-danger">Refund applied</Badge>
        </div>
        <div className="ml-auto text-primary text-end">{refundAmount}</div>
      </div>
    )
  }

  renderFulfilledTag() {
    const { orderFulfilled } = this.props

    if (orderFulfilled !== true) {
      return null
    }

    return (
      <div className="row order-summary-total">
        <div className="col-12 px-3 py-3 py-md-0">
          <div className="d-flex justify-content-between">
            <div className="flex-grow-1">
              <Badge className="bg-success float-right">Paid</Badge>
            </div>
          </div>
        </div>
      </div>
    )
  }

  renderTaxes() {
    const { taxes } = this.props

    if (!taxes || taxes.length === 0) {
      return null
    }

    return taxes.map<React$Element<"div">>(tax => (
      <div
        className="d-flex justify-content-between order-summary-tax"
        key={`${tax.tax_rate_name}-${tax.rate}`}
      >
        <div className="flex-grow-1">
          {tax.tax_rate_name} ({Number(tax.rate)}%)
        </div>
        <div className="ml-auto">
          {formatLocalePrice(Number(tax.tax_amount))}
        </div>
      </div>
    ))
  }

  renderAppliedCoupons() {
    const { discounts, totalPrice, discountedPrice } = this.props

    if (discounts === null || discounts.length === 0) {
      return null
    }

    let discountAmountText = null
    const discountAmount = Number(discounts[0].amount)

    switch (discounts[0].discount_type) {
    case "percent-off":
      discountAmountText = `${discountAmount}% off`
      break

    case "dollars-off":
      discountAmountText = `-${formatLocalePrice(discountAmount)}`
      break

    case "paid-amount-off":
      // The API stores this discount's amount as 0: its value is the price
      // already paid for a purchase in the program, resolved per learner and
      // only visible here as the gap between the two basket prices.
      discountAmountText = `-${formatLocalePrice(
        totalPrice - discountedPrice
      )}`
      break

    default:
      discountAmountText = `Fixed Price: ${formatLocalePrice(discountAmount)}`
      break
    }

    return (
      <div className="d-flex justify-content-between">
        <div className="flex-grow-1 w-75">
          Coupon applied (
          <em className="fw-bold text-primary">{discounts[0].discount_code}</em>{" "}
          )
        </div>
        <div className="ml-auto text-primary text-end">
          {discountAmountText}
        </div>
      </div>
    )
  }

  getCheckoutUrl() {
    return this.props.isAuthenticated ?
      "/checkout/to_payment" :
      "/checkout/anonymous/"
  }

  goToCheckout() {
    const { onCheckout } = this.props
    if (onCheckout) {
      onCheckout(this.getCheckoutUrl())
    } else {
      window.location = this.getCheckoutUrl()
    }
  }

  // True while a coupon request is out. One at a time, so an earlier code's
  // response can't send a later Place Order to checkout before its code applies.
  couponSubmitPending = false

  handlePlaceOrder = async () => {
    if (this.couponSubmitPending) {
      return
    }
    const formik = this.formikRef.current
    const { discounts } = this.props

    // If there's already a discount applied and no new coupon code, proceed to payment
    if (
      discounts &&
      discounts.length > 0 &&
      (!formik || !formik.values.couponCode || !formik.values.couponCode.trim())
    ) {
      this.goToCheckout()
      return
    }

    // Check if formik exists and couponCode has a value
    if (formik && formik.values.couponCode && formik.values.couponCode.trim()) {
      // Flag this is from Place Order button
      this.setState({ submittingPlaceOrder: true })
      await formik.submitForm()
    } else {
      // No coupon code, proceed directly to payment
      this.goToCheckout()
    }
  }

  clearCouponField() {
    const formik = this.formikRef.current
    if (formik) {
      formik.setFieldValue("couponCode", "")
      formik.resetForm({ values: { couponCode: "" } })
    }
  }

  render() {
    const {
      orderFulfilled,
      discountedPrice,
      totalPrice,
      discounts,
      taxes,
      grandTotal,
      addDiscount,
      cardTitle,
      refunds,
      isAuthenticated
    } = this.props

    const fmtPrice = formatLocalePrice(totalPrice)
    const fmtDiscountPrice = formatLocalePrice(discountedPrice)
    // With tax, the total is the price after discounts plus tax.
    const fmtTotal =
      taxes &&
      taxes.length > 0 &&
      grandTotal !== undefined &&
      grandTotal !== null ?
        formatLocalePrice(Number(grandTotal)) :
        fmtDiscountPrice || fmtPrice
    const title = cardTitle ? cardTitle : "Order Summary"

    return (
      <div className="order-summary container std-card" key="ordersummarycard">
        <div className="std-card-body checkout-page">
          <h3 id="summary-card-title">{title}</h3>

          <div className="order-pricing-info">
            <div className="d-flex justify-content-between">
              <div className="flex-grow-1">Price</div>
              <div className="ml-auto">{fmtPrice}</div>
            </div>

            {this.renderAppliedCoupons()}
            {this.renderTaxes()}
            {refunds === null || refunds.length === 0 ?
              this.renderFulfilledTag() :
              this.renderRefunds()}
          </div>

          <div className="d-flex justify-content-between">
            <div className="flex-grow-1">
              <h5>Total</h5>
            </div>
            <div className="ml-auto">
              <h5>{fmtTotal}</h5>
            </div>
          </div>

          {!orderFulfilled && isAuthenticated ? (
            <Formik
              innerRef={this.formikRef}
              initialValues={{ couponCode: "" }}
              enableReinitialize={true}
              // No validators: blur validation would only wipe the server's
              // error, and the layout shift makes the click after it miss.
              validateOnBlur={false}
              onSubmit={async (values, formikHelpers) => {
                if (this.couponSubmitPending) {
                  return
                }
                this.couponSubmitPending = true
                try {
                  const applied = addDiscount ?
                    await addDiscount(values, formikHelpers) :
                    false

                  if (applied) {
                    // Clear the coupon code field after successful application
                    this.clearCouponField()

                    if (this.state.submittingPlaceOrder) {
                      // Redirect only if there were no errors and this was from Place Order button
                      this.goToCheckout()
                    }
                  }
                } finally {
                  this.couponSubmitPending = false
                  this.setState({ submittingPlaceOrder: false })
                }
              }}
            >
              <ApplyCouponForm discounts={discounts} />
            </Formik>
          ) : null}

          {(totalPrice > 0 || discounts) && !orderFulfilled ? (
            <div>
              <Button
                id="place-order-button"
                className="btn btn-primary btn-gradient-red-to-blue btn-place-order"
                onClick={this.handlePlaceOrder}
              >
                Place your order
              </Button>
            </div>
          ) : null}

          {(totalPrice > 0 || discounts) && !orderFulfilled ? (
            <div className="cart-text-smaller">
              By placing my order I agree to the{" "}
              <a
                href="https://learn.mit.edu/terms/"
                target="_blank"
                rel="noreferrer"
              >
                MIT Learn Terms of Service
              </a>
              .
            </div>
          ) : null}
        </div>
      </div>
    )
  }
}
