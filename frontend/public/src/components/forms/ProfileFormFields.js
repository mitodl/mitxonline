import React from "react"
import moment from "moment"
import { range, reverse } from "ramda"
import { ErrorMessage, Field } from "formik"
import * as yup from "yup"

import FormError from "./elements/FormError"
import CardLabel from "../input/CardLabel"

export const NAME_REGEX =
  /^(?![~!@&)(+:'.?,-])(?!.*[(/^$#*=[\]`%_;\\<>{}"|)]).*$/

const seedYear = moment().year()

// Field Error messages
export const NAME_REGEX_FAIL_MESSAGE =
  "Name cannot start with a special character (~!@&)(+:'.?,-), and cannot contain any of (/^$#*=[]`%_;\\<>{}\"|)"

export const legalAddressCountryValidation = yup.object().shape({
  legal_address: yup.object().shape({
    country: yup
      .string()
      .required()
      .label("Country")
      .matches(/^[A-Z]+$/, "Country code must be uppercase letters only")
      .min(2, "Country code must be exactly 2 letters")
      .max(2, "Country code must be exactly 2 letters"),
    state: yup
      .string()
      .label("State")
      .when("country", {
        is:        value => value === "US" || value === "CA",
        then:      yup.string().required().typeError("State is a required field"),
        otherwise: yup.string().nullable()
      })
  }),
  user_profile: yup.object().shape({
    year_of_birth: yup
      .number()
      .min(13 - new Date().getFullYear())
      .label("Year of Birth")
      .required()
  })
})

// Countries where export compliance (CyberSource) also needs a state and postal code.
const SUBDIVISION_COUNTRIES = ["US", "CA"]

export const complianceAddressValidation = legalAddressCountryValidation.concat(
  yup.object().shape({
    legal_address: yup.object().shape({
      first_name:       yup.string().trim().required().label("First Name"),
      last_name:        yup.string().trim().required().label("Last Name"),
      street_address_1: yup.string().trim().required().label("Address"),
      city:             yup.string().trim().required().label("City"),
      postal_code:      yup
        .string()
        .label("Postal Code")
        .when("country", {
          is:        value => SUBDIVISION_COUNTRIES.includes(value),
          then:      yup.string().trim().required(),
          otherwise: yup.string()
        })
    })
  })
)

/*
 * Whether the user has to fill in more of their legal address before checkout.
 * compliance_missing_fields always reports state and postal code when they're
 * empty, but they only block the export compliance check for US/CA, so they
 * are ignored elsewhere - otherwise those learners could never clear the gate.
 */
export const needsComplianceInfo = (user: ?CurrentUser): boolean => {
  if (!user || !user.is_authenticated) {
    return false
  }
  const missing = user.compliance_missing_fields || []
  const country = user.legal_address ? user.legal_address.country : ""
  return SUBDIVISION_COUNTRIES.includes(country) ?
    missing.length > 0 :
    missing.some(field => field !== "state" && field !== "postal_code")
}

type LegalAddressProps = {
  countries: Array<Country>,
  setFieldValue: Function,
  setFieldTouched: Function,
  values: Object
}

export const findStates = (country: string, countries: Array<Country>) => {
  if (!countries) {
    return null
  }

  const foundCountry = countries.find(elem => elem.code === country)
  return foundCountry && foundCountry.states && foundCountry.states.length > 0 ?
    foundCountry.states :
    null
}

const renderYearOfBirthField = errors => {
  const hasError =
    errors && errors.user_profile && errors.user_profile.year_of_birth
  return (
    <div>
      <CardLabel
        htmlFor="user_profile.year_of_birth"
        isRequired={true}
        label="Year of Birth"
      />
      <Field
        component="select"
        name="user_profile.year_of_birth"
        id="user_profile.year_of_birth"
        className="form-control"
        autoComplete="bday-year"
        aria-invalid={hasError ? "true" : null}
        aria-describedby={hasError ? "year-of-birth-error" : null}
        required
        title="Select your year of birth."
      >
        <option value="">-----</option>
        {reverse(range(seedYear - 120, seedYear - 13)).map((year, i) => (
          <option key={i} value={year}>
            {year}
          </option>
        ))}
      </Field>
      <ErrorMessage
        id="year-of-birth-error"
        name="user_profile.year_of_birth"
        component={FormError}
      />
    </div>
  )
}

export const LegalAddressCountryFields = ({
  errors,
  countries,
  values,
  rejectedFields = []
}: LegalAddressProps & { rejectedFields?: Array<string> }) => {
  const addressErrors = (errors && errors.legal_address) || {}
  // Checkout rejected the field (e.g. a state CyberSource refused), and the
  // form's own validation, which takes precedence, hasn't flagged it.
  const rejected = name => rejectedFields.includes(name) && !addressErrors[name]
  const [showYearOfBirthField, setShowYearOfBirthField] = React.useState(
    values.user_profile.year_of_birth === ""
  )
  // Show country field if country is not set, or if it's set to US or CA, and no state is selected,
  // or if checkout rejected the country or state
  const [showCountryField, setShowCountryField] = React.useState(
    values.legal_address.country === "" ||
      ((values.legal_address.country === "US" ||
        values.legal_address.country === "CA") &&
        !values.legal_address.state) ||
      rejectedFields.includes("country") ||
      rejectedFields.includes("state")
  )

  React.useEffect(() => {
    if (values.user_profile.year_of_birth === "") {
      setShowYearOfBirthField(true)
    }
    if (
      values.legal_address.country === "" ||
      ((values.legal_address.country === "US" ||
        values.legal_address.country === "CA") &&
        !values.legal_address.state)
    ) {
      setShowCountryField(true)
    }
  }, [
    values.user_profile.year_of_birth,
    values.legal_address.country,
    values.legal_address.state
  ])

  return (
    <React.Fragment>
      {showYearOfBirthField ? (
        <div className="form-group">{renderYearOfBirthField(errors)}</div>
      ) : null}
      {showCountryField ? (
        <div>
          <div className="form-group">
            <CardLabel
              htmlFor="legal_address.country"
              isRequired={true}
              label="Country"
            />
            <Field
              component="select"
              name="legal_address.country"
              id="legal_address.country"
              aria-invalid={
                addressErrors.country || rejected("country") ? "true" : null
              }
              aria-describedby={
                addressErrors.country || rejected("country") ?
                  "country-error" :
                  null
              }
              className="form-control"
              autoComplete="country"
              required
              title="The country where you live."
            >
              <option value="">-----</option>
              {countries ?
                countries.map((country, i) => (
                  <option key={i} value={country.code}>
                    {country.name}
                  </option>
                )) :
                null}
            </Field>
            {rejected("country") ? (
              <FormError id="country-error">
                Please enter a valid country.
              </FormError>
            ) : (
              <ErrorMessage
                id="country-error"
                name="legal_address.country"
                component={FormError}
              />
            )}
          </div>
          {findStates(values.legal_address.country, countries) ? (
            <div className="form-group">
              <CardLabel
                htmlFor="legal_address.state"
                isRequired={true}
                label="State"
              />
              <Field
                component="select"
                name="legal_address.state"
                id="legal_address.state"
                aria-invalid={
                  addressErrors.state || rejected("state") ? "true" : null
                }
                aria-describedby={
                  addressErrors.state || rejected("state") ?
                    "state-error" :
                    null
                }
                aria-description="The state, territory, or province where you live."
                className="form-control"
                autoComplete="state"
                title="The state, territory, or province where you live."
                required
              >
                <option value="">-----</option>
                {findStates(values.legal_address.country, countries) ?
                  findStates(values.legal_address.country, countries).map(
                    (state, i) => (
                      <option key={i} value={state.code}>
                        {state.name}
                      </option>
                    )
                  ) :
                  null}
              </Field>
              {rejected("state") ? (
                <FormError id="state-error">
                  Please enter a valid state.
                </FormError>
              ) : (
                <ErrorMessage
                  id="state-error"
                  name="legal_address.state"
                  component={FormError}
                />
              )}
            </div>
          ) : null}
        </div>
      ) : null}
    </React.Fragment>
  )
}

// maxLength mirrors the LegalAddressSerializer limits.
const COMPLIANCE_TEXT_FIELDS = [
  {
    name:         "first_name",
    label:        "First Name",
    autoComplete: "given-name",
    maxLength:    60
  },
  {
    name:         "last_name",
    label:        "Last Name",
    autoComplete: "family-name",
    maxLength:    60
  },
  {
    name:         "street_address_1",
    label:        "Address",
    autoComplete: "address-line1",
    maxLength:    255
  },
  // Optional, so only shown when checkout rejected it.
  {
    name:         "street_address_2",
    label:        "Address Line 2",
    autoComplete: "address-line2",
    maxLength:    255,
    optional:     true
  },
  {
    name:         "city",
    label:        "City",
    autoComplete: "address-level2",
    maxLength:    255
  },
  {
    name:         "postal_code",
    label:        "Postal Code",
    autoComplete: "postal-code",
    maxLength:    20
  }
]

/*
 * The legal address fields export compliance needs beyond country/state.
 * Only fields that were empty when the form opened are shown, so a field
 * doesn't disappear while the learner types into it - plus any checkout
 * rejected (rejectedFields: e.g. a last name CyberSource refused), which are
 * flagged even though they're filled in.
 */
export const LegalAddressComplianceFields = ({
  errors,
  values,
  rejectedFields = []
}: {
  errors: Object,
  values: Object,
  rejectedFields?: Array<string>
}) => {
  const addressErrors = (errors && errors.legal_address) || {}
  const [emptyOnOpen] = React.useState(() =>
    COMPLIANCE_TEXT_FIELDS.filter(
      field =>
        !field.optional && !(values.legal_address[field.name] || "").trim()
    ).map(field => field.name)
  )
  const showsPostalCode = SUBDIVISION_COUNTRIES.includes(
    values.legal_address.country
  )

  return (
    <React.Fragment>
      {COMPLIANCE_TEXT_FIELDS.filter(
        field =>
          (emptyOnOpen.includes(field.name) ||
            rejectedFields.includes(field.name)) &&
          (field.name !== "postal_code" ||
            showsPostalCode ||
            rejectedFields.includes("postal_code"))
      ).map(field => {
        const fieldName = `legal_address.${field.name}`
        const errorId = `${field.name}-error`
        // The form's own validation error takes precedence over the rejection.
        const rejected =
          rejectedFields.includes(field.name) && !addressErrors[field.name]
        return (
          <div className="form-group" key={field.name}>
            <CardLabel
              htmlFor={fieldName}
              isRequired={!field.optional}
              label={field.label}
            />
            <Field
              type="text"
              name={fieldName}
              id={fieldName}
              className="form-control"
              autoComplete={field.autoComplete}
              maxLength={field.maxLength}
              aria-invalid={
                addressErrors[field.name] || rejected ? "true" : null
              }
              aria-describedby={
                addressErrors[field.name] || rejected ? errorId : null
              }
              required={!field.optional}
            />
            {rejected ? (
              <FormError id={errorId}>
                Please enter a valid {field.label.toLowerCase()}.
              </FormError>
            ) : (
              <ErrorMessage
                id={errorId}
                name={fieldName}
                component={FormError}
              />
            )}
          </div>
        )
      })}
    </React.Fragment>
  )
}
