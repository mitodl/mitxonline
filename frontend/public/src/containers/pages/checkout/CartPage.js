// @flow
/* global SETTINGS: false */
import React from "react"
import DocumentTitle from "react-document-title"
import { CART_DISPLAY_PAGE_TITLE } from "../../../constants"
import { compose } from "redux"
import { connect } from "react-redux"
import { mutateAsync } from "redux-query"
import { connectRequest } from "redux-query-react"
import { createStructuredSelector } from "reselect"
import { pathOr } from "ramda"
// $FlowFixMe
import { Modal, ModalBody, ModalHeader } from "reactstrap"

import type { BasketItem, Discount, Tax } from "../../../flow/cartTypes"
import type { Country, CurrentUser } from "../../../flow/authTypes"

import Loader from "../../../components/Loader"
import { CartItemCard } from "../../../components/CartItemCard"
import { OrderSummaryCard } from "../../../components/OrderSummaryCard"
import AddlProfileFieldsForm from "../../../components/forms/AddlProfileFieldsForm"
import {
  findStates,
  needsComplianceInfo
} from "../../../components/forms/ProfileFormFields"

import {
  cartQuery,
  cartQueryKey,
  cartSelector,
  totalPriceSelector,
  discountedPriceSelector,
  discountSelector,
  taxesSelector,
  grandTotalSelector,
  applyDiscountCodeMutation
} from "../../../lib/queries/cart"
import users, { currentUserSelector } from "../../../lib/queries/users"

import type { Location, RouterHistory } from "react-router"
import { isSuccessResponse } from "../../../lib/util"
import { addUserNotification } from "../../../actions"

type Props = {
  history: RouterHistory,
  location?: Location,
  cartItems: Array<BasketItem>,
  totalPrice: number,
  discountedPrice: number,
  taxes: Array<Tax>,
  grandTotal: ?string,
  discounts: Array<Discount>,
  isLoading: boolean,
  applyDiscountCode: (code: string) => Promise<any>,
  addUserNotification: Function,
  forceRequest: Function,
  currentUser: ?CurrentUser,
  countries: Array<Country>,
  updateProfile: (profileData: Object) => Promise<any>
}

type CartState = {
  checkoutUrl: string
}

/*
 * Fields checkout sent the learner back to fix, e.g. a last name CyberSource
 * refused: /checkout/to_payment redirects to /cart/?profile_incomplete=last_name.
 */
export const rejectedFieldsFromLocation = (
  location: ?Location
): Array<string> =>
  (
    new URLSearchParams(location ? location.search : "").get(
      "profile_incomplete"
    ) || ""
  )
    .split(",")
    .filter(Boolean)

export class CartPage extends React.Component<Props, CartState> {
  state = {
    checkoutUrl: ""
  }

  componentDidMount() {
    if (rejectedFieldsFromLocation(this.props.location).length > 0) {
      this.setState({ checkoutUrl: "/checkout/to_payment" })
    }
  }

  handleCheckout(checkoutUrl: string) {
    if (needsComplianceInfo(this.props.currentUser)) {
      this.setState({ checkoutUrl })
    } else {
      window.location = checkoutUrl
    }
  }

  async saveProfile(values: Object, { setSubmitting, setErrors }: Object) {
    const { currentUser, updateProfile, countries } = this.props
    const currentYearOfBirth = pathOr(
      null,
      ["user_profile", "year_of_birth"],
      currentUser
    )
    const legalAddress = { ...values.legal_address }
    // Only countries with a state list (the US and Canada) can hold a state.
    // Clear one left over from before: the dialog can't show it to be
    // corrected, and CyberSource may reject it.
    if (
      countries &&
      legalAddress.state &&
      !findStates(legalAddress.country, countries)
    ) {
      legalAddress.state = ""
    }
    const profileData: Object = { legal_address: legalAddress }
    // UserSerializer.update recomputes addl_field_flag from the user_profile
    // payload, so sending year_of_birth alone would clear it.
    if (
      String(values.user_profile.year_of_birth) !== String(currentYearOfBirth)
    ) {
      profileData.user_profile = {
        year_of_birth: values.user_profile.year_of_birth
      }
    }

    try {
      const resp = await updateProfile(profileData)
      if (isSuccessResponse(resp)) {
        window.location = this.state.checkoutUrl
      } else if (resp.body && resp.body.errors) {
        // e.g. {errors: {legal_address: {city: ["..."]}}}
        setErrors(resp.body.errors)
      }
    } finally {
      setSubmitting(false)
    }
  }

  closeComplianceModal = () => this.setState({ checkoutUrl: "" })

  renderComplianceInfoModal() {
    const { currentUser, countries, location } = this.props
    const { checkoutUrl } = this.state
    const rejectedFields = rejectedFieldsFromLocation(location)

    if (!currentUser || !currentUser.is_authenticated) {
      return null
    }

    return (
      <Modal
        id="compliance-info-dialog"
        className="upgrade-enrollment-modal"
        isOpen={Boolean(checkoutUrl)}
        toggle={this.closeComplianceModal}
      >
        <ModalHeader toggle={this.closeComplianceModal}>
          Provide More Info
        </ModalHeader>
        <ModalBody>
          <p>
            {rejectedFields.length > 0 ?
              "We couldn't verify some of your details. Please check the highlighted fields and try again." :
              "We need a few more details about you before you can place your order."}
          </p>
          <AddlProfileFieldsForm
            onSubmit={this.saveProfile.bind(this)}
            user={currentUser}
            countries={countries}
            requireComplianceFields={true}
            rejectedFields={rejectedFields}
          />
        </ModalBody>
      </Modal>
    )
  }

  async addDiscount(ev: Object, { setErrors }: any): Promise<boolean> {
    const subbedCode = String(ev.couponCode || "").trim()
    const { applyDiscountCode, forceRequest } = this.props

    if (!subbedCode) {
      return false
    }

    const resp = await applyDiscountCode(subbedCode)

    if (isSuccessResponse(resp)) {
      // Discount successfully applied, re-fetch cart
      forceRequest()
      return true
    }
    // Show error in the input field. Only a 404 means the code was rejected;
    // anything else (no basket, server error) says nothing about the code.
    setErrors({
      couponCode:
        resp.status === 404 ?
          `Discount code ${subbedCode} is invalid.` :
          "We couldn't apply that code right now. Please try again."
    })
    return false
  }
  renderCartItemCard(cartItem: BasketItem) {
    return (
      <CartItemCard
        key={`cartsummarycard_${cartItem.product.id}`}
        product={cartItem.product}
      />
    )
  }

  renderEmptyCartCard() {
    return (
      <div
        className="enrolled-item container card mb-4 rounded-0 flex-grow-1"
        key="cartsummarycard"
      >
        <div className="row d-flex flex-sm-columm p-md-3">
          <div className="flex-grow-1 mx-3 d-sm-flex flex-column">
            <div className="detail">Your cart is empty.</div>
          </div>
        </div>
      </div>
    )
  }

  renderOrderSummaryCard() {
    const {
      totalPrice,
      discountedPrice,
      discounts,
      taxes,
      grandTotal,
      currentUser
    } = this.props
    const refunds = []

    return (
      <OrderSummaryCard
        totalPrice={totalPrice}
        orderFulfilled={false}
        discountedPrice={discountedPrice}
        discounts={discounts}
        taxes={taxes}
        grandTotal={grandTotal}
        refunds={refunds}
        addDiscount={this.addDiscount.bind(this)}
        isAuthenticated={Boolean(currentUser && currentUser.is_authenticated)}
        onCheckout={this.handleCheckout.bind(this)}
      />
    )
  }

  renderFinancialAssistanceOffer() {
    const { cartItems, discounts, currentUser } = this.props

    if (!currentUser || !currentUser.is_authenticated) {
      return null
    }

    let userFlexiblePriceExists = false
    // Check if there are any discounts, and if those discounts are for flexible pricing.
    if (
      discounts &&
      discounts.length > 0 &&
      typeof discounts.find(
        discount => discount.payment_type === "financial-assistance"
      ) !== "undefined"
    ) {
      userFlexiblePriceExists = true
    }

    if (
      cartItems &&
      cartItems.length > 0 &&
      userFlexiblePriceExists === false
    ) {
      const purchasableObject =
        cartItems[0].product && cartItems[0].product.purchasable_object
      const financialAssistanceUrl =
        purchasableObject &&
        purchasableObject.course &&
        purchasableObject.course.page &&
        purchasableObject.course.page.financial_assistance_form_url

      if (financialAssistanceUrl) {
        return <a href={financialAssistanceUrl}>Need financial assistance?</a>
      }
    }
  }

  render() {
    const { cartItems, isLoading } = this.props

    return (
      <DocumentTitle
        title={`${SETTINGS.site_name} | ${CART_DISPLAY_PAGE_TITLE}`}
      >
        <Loader isLoading={isLoading}>
          <div role="banner" className="std-page-header">
            <h1>{CART_DISPLAY_PAGE_TITLE}</h1>
          </div>
          <div className="std-page-body cart container">
            <div className="row d-flex flex-column-reverse flex-md-column flex-lg-row">
              <div className="col-lg-8 enrolled-items">
                <p className="purchase-block-intro">
                  You are about to purchase the following:
                </p>
                {cartItems && cartItems.length > 0 ?
                  cartItems.map(this.renderCartItemCard.bind(this)) :
                  this.renderEmptyCartCard()}
              </div>
              <div className="col-lg-4 summary-cards">
                <div className="d-md-flex cart-helptext">
                  <div>{this.renderFinancialAssistanceOffer()}</div>
                  <div className="text-right ms-auto">
                    <a
                      href="https://support.learn.mit.edu/"
                      target="_blank"
                      rel="noreferrer"
                    >
                      Help &amp; FAQs
                    </a>
                  </div>
                </div>
                {this.renderOrderSummaryCard()}
              </div>
            </div>
            {this.renderComplianceInfoModal()}
          </div>
        </Loader>
      </DocumentTitle>
    )
  }
}

const applyDiscountCode = (code: string) =>
  mutateAsync(applyDiscountCodeMutation(code))

const updateProfile = (profileData: Object) =>
  mutateAsync(users.editProfileMutation(profileData))

const mapStateToProps = createStructuredSelector({
  cartItems:       cartSelector,
  totalPrice:      totalPriceSelector,
  discountedPrice: discountedPriceSelector,
  discounts:       discountSelector,
  taxes:           taxesSelector,
  grandTotal:      grandTotalSelector,
  isLoading:       pathOr(true, ["queries", cartQueryKey, "isPending"]),
  currentUser:     currentUserSelector,
  countries:       users.countriesSelector
})

const mapDispatchToProps = {
  addUserNotification,
  applyDiscountCode,
  updateProfile
}

// Countries are only needed by the profile modal.
export const mapPropsToConfig = ({ currentUser, location }: Object) =>
  needsComplianceInfo(currentUser) ||
  rejectedFieldsFromLocation(location).length > 0 ?
    [cartQuery(), users.countriesQuery()] :
    [cartQuery()]

export default compose(
  connect(mapStateToProps, mapDispatchToProps),
  connectRequest(mapPropsToConfig)
)(CartPage)
