import React from "react"
import { Form, ErrorMessage, Field } from "formik"
import FormError from "./elements/FormError"
import { ConnectedFocusError } from "focus-formik-error"

type Props = {
  discounts: Array<Object>
}

const ApplyCouponForm = ({ discounts }: Props) => (
  <Form>
    <ConnectedFocusError />
    <div className="coupon-form">
      <div className="d-flex align-content-end align-items-end justify-content-between flex-sm-column flex-md-row">
        <div className="form-group">
          <label htmlFor="couponCode" className="fw-bold">
            Coupon code
          </label>
          <Field name="couponCode">
            {({ field, meta }) => (
              <input
                {...field}
                type="text"
                id="couponCode"
                className="form-control"
                autoComplete="off"
                aria-invalid={meta.touched && meta.error ? "true" : null}
                aria-describedby="couponCodeError"
              />
            )}
          </Field>
        </div>

        <button
          className="btn btn-primary btn-gradient-red-to-blue btn-apply-coupon"
          type="submit"
          aria-label="Apply coupon"
        >
          Apply
        </button>
      </div>
      {/* Kept outside the input/Apply row: that row bottom-aligns its items,
          so an error inside .form-group would drop Apply level with the
          error text instead of the input. */}
      <ErrorMessage
        name="couponCode"
        id="couponCodeError"
        component={FormError}
      />
      {discounts && discounts.length > 0 && (
        <div
          id="codeApplicationWarning"
          className="text-primary font-weight-bold cart-text-smaller"
        >
          Adding another coupon will replace the currently applied coupon.
        </div>
      )}
    </div>
  </Form>
)

export default ApplyCouponForm
