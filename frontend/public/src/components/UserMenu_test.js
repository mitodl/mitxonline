// @flow
import React from "react"
import { assert } from "chai"
import { shallow } from "enzyme"

import UserMenu from "./UserMenu"
import { routes } from "../lib/urls"
import { makeUser } from "../factories/user"

describe("UserMenu component", () => {
  const user = makeUser()
  it("has the correct number of menu links", () => {
    const userMenu = shallow(
      <UserMenu currentUser={user} useScreenOverlay={false} />
    )
    assert.lengthOf(userMenu.find("MixedLink"), 1)
    assert.lengthOf(userMenu.find("a"), 4)
  })
  ;[
    ["Dashboard", routes.dashboard],
    ["Profile", routes.profile],
    ["Account", routes.accountSettings]
  ].forEach(([label, href]) => {
    it(`links to ${label} with a full page load`, () => {
      const link = shallow(
        <UserMenu currentUser={user} useScreenOverlay={false} />
      ).find(`a[aria-label='${label}']`)
      assert.equal(link.prop("href"), href)
    })
  })

  it("has the correct class applied to menu items in the mobile view", () => {
    assert.lengthOf(
      shallow(<UserMenu currentUser={user} useScreenOverlay={true} />).find(
        "ul li"
      ),
      6
    )
  })

  it("links to the catalog with a full page load in the mobile view", () => {
    const link = shallow(
      <UserMenu currentUser={user} useScreenOverlay={true} />
    ).find("a[aria-label='Catalog']")
    assert.equal(link.prop("href"), routes.catalog)
  })

  it("has a link to logout", () => {
    assert.equal(
      shallow(<UserMenu currentUser={user} useScreenOverlay={false} />)
        .find("a[aria-label='Sign Out']")
        .prop("href"),
      routes.logout
    )
  })
})
