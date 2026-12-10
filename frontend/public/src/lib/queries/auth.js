// @flow
import { pathOr } from "ramda"

import { getCsrfOptions } from "./util"

import type { updateEmailResponse } from "../../flow/authTypes"

export const updateEmailSelector = pathOr(null, ["entities", "updateEmail"])

export default {
  changeEmailMutation: (newEmail: string, password: string) => ({
    url:     "/api/change-emails/",
    options: {
      ...getCsrfOptions(),
      method: "POST"
    },
    body: {
      new_email: newEmail,
      password:  password
    }
  }),

  confirmEmailMutation: (code: string) => ({
    queryKey:  "updateEmail",
    url:       `/api/change-emails/${code}/`,
    transform: (json: ?updateEmailResponse) => ({
      updateEmail: json
    }),
    update: {
      updateEmail: (prev: updateEmailResponse, next: updateEmailResponse) =>
        next
    },
    options: {
      ...getCsrfOptions(),
      method: "PATCH"
    },
    body: {
      confirmed: true
    }
  })
}
