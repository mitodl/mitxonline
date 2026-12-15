// @flow
import React from "react"
import { assert } from "chai"
import { shallow } from "enzyme"

import AnonymousMenu from "./AnonymousMenu"
import { routes } from "../lib/urls"

describe("AnonymousMenu component", () => {
  [true, false].forEach(mobileView => {
    it(`has a catalog link and a gateway login link when mobileView=${String(
      mobileView
    )}`, () => {
      const links = shallow(<AnonymousMenu mobileView={mobileView} />).find(
        "MixedLink"
      )
      assert.equal(links.length, 2)
      assert.equal(links.at(0).prop("dest"), routes.catalog)
      assert.equal(links.at(1).prop("dest"), routes.apiGatewayLogin)
    })
  })
})
