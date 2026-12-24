// @flow
/* global SETTINGS:false */
import React from "react"
import { assert } from "chai"
import { shallow } from "enzyme"

import TopBar from "./TopBar"
import { routes } from "../lib/urls"
import { makeUser, makeAnonymousUser } from "../factories/user"

describe("TopBar component", () => {
  describe("for anonymous users", () => {
    const user = makeAnonymousUser()
    const cartItemsCount = 0

    it("has an AnonymousMenu component", () => {
      assert.isOk(
        shallow(
          <TopBar
            currentUser={user}
            cartItemsCount={cartItemsCount}
            location={null}
          />
        )
          .find("AnonymousMenu")
          .exists()
      )
    })
  })

  describe("for logged in users", () => {
    const user = makeUser()
    const cartItemsCount = 3
    it("has a UserMenu component", () => {
      assert.isOk(
        shallow(
          <TopBar
            currentUser={user}
            cartItemsCount={cartItemsCount}
            location={null}
          />
        )
          .find("UserMenu")
          .exists()
      )
    })
    ;[true, false].forEach(newCartDesign => {
      it(`links to the catalog with a full page load when new-cart-design=${String(
        newCartDesign
      )}`, () => {
        const features = SETTINGS.features
        SETTINGS.features = { "new-cart-design": newCartDesign }
        try {
          // A plain anchor: the catalog lives on MIT Learn, so it needs a page load
          assert.equal(
            shallow(
              <TopBar
                currentUser={user}
                cartItemsCount={cartItemsCount}
                location={null}
              />
            )
              .find("a#catalog")
              .prop("href"),
            routes.catalog
          )
        } finally {
          SETTINGS.features = features
        }
      })
    })
  })
})
