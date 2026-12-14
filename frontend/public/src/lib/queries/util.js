// @flow
import { nthArg } from "ramda"

import { getCSRFCookie } from "../api"

// replace the previous state with the next state without merging
export const nextState = nthArg(1)

export const getCsrfOptions = () => ({
  headers: {
    "X-CSRFTOKEN": getCSRFCookie()
  }
})

export const getQueries = (state: Object) => state.queries
export const getEntities = (state: Object) => state.entities
