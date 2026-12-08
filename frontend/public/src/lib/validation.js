// @flow
import * as yup from "yup"

// Field validations

export const usernameFieldErrorMessage =
  "Username must be between 3 and 30 characters."

const validEmailRegex =
  /^(([^<>()[\]\\.,;:\s@"]+(\.[^<>()[\]\\.,;:\s@"]+)*)|(".+"))@((\[[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}])|(([a-zA-Z\-0-9]+\.)+[a-zA-Z]{2,}))$/

const validEmailErrorMessage = "Please enter a valid email address."

export const passwordField = yup.string().required().label("Password")

export const emailField = yup
  .string()
  .label("Email")
  .required()
  .matches(validEmailRegex, validEmailErrorMessage)

export const changeEmailFormValidation = (currentEmail: string) =>
  yup.object().shape({
    email: emailField
      .label("New Email")
      .test(
        "emails must be different",
        "New email must be different from current email.",
        function(newEmail) {
          if (currentEmail === newEmail) return false
          return true
        }
      ),
    confirmPasswordEmailChange: passwordField.label("Confirm New Password")
  })
