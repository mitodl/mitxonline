// @flow
import qs from "query-string"

/**
 * Send the browser to the API gateway login, returning to the current page
 * afterwards.
 */
export const generateLoginRedirectUrl = () => {
  const { pathname, search, hash } = window.location

  const next = `${pathname}${search}${hash}`

  window.location = `/login/?${qs.stringify({ next })}`
}
