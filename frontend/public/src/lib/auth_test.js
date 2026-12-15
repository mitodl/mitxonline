// @flow
import { assert } from "chai"

import { generateLoginRedirectUrl } from "./auth"

describe("auth lib function", () => {
  it("generateLoginRedirectUrl should set window.location to /login/ w/ a redirect url", () => {
    window.location = "/protected/route?var=abc"
    generateLoginRedirectUrl()
    assert.equal(
      window.location.toString(),
      "http://fake/login/?next=%2Fprotected%2Froute%3Fvar%3Dabc"
    )
  })
})
