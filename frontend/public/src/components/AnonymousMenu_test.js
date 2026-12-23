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
      const menu = shallow(<AnonymousMenu mobileView={mobileView} />)
      // A plain anchor: the catalog lives on MIT Learn, so it needs a page load
      assert.equal(menu.find("a#catalog").prop("href"), routes.catalog)
      const links = menu.find("MixedLink")
      assert.equal(links.length, 1)
      assert.equal(links.at(0).prop("dest"), routes.apiGatewayLogin)
    })
  })
})
