// @flow
import { assert } from "chai"

import AccountSettingsPage, {
  AccountSettingsPage as InnerAccountSettingsPage
} from "./AccountSettingsPage"
import IntegrationTestHelper from "../../../util/integration_test_helper"
import { makeUser } from "../../../factories/user"

describe("AccountSettingsPage", () => {
  const user = makeUser()

  let helper, renderPage

  beforeEach(() => {
    helper = new IntegrationTestHelper()

    renderPage = helper.configureShallowRenderer(
      AccountSettingsPage,
      InnerAccountSettingsPage,
      {},
      {}
    )
  })

  afterEach(() => {
    helper.cleanup()
  })

  it("shows the email and links to the gateway to change it", async () => {
    const { inner } = await renderPage({
      entities: {
        currentUser: user
      }
    })

    assert.equal(inner.find(".email-section .row").text(), user.email)
    const changeEmailBtn = inner.find("a[aria-label='change email']")
    assert.ok(changeEmailBtn.exists())
    assert.equal(
      changeEmailBtn.prop("href"),
      "/account/action/start/update-email/"
    )
  })

  it("links to the gateway to change the password", async () => {
    const { inner } = await renderPage({
      entities: {
        currentUser: user
      }
    })

    const changePasswordBtn = inner.find("a[aria-label='change password']")
    assert.ok(changePasswordBtn.exists())
    assert.equal(
      changePasswordBtn.prop("href"),
      "/account/action/start/update-password/"
    )
  })
})
