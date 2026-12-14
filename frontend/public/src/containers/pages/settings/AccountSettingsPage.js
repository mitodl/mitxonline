// @flow
/* global SETTINGS: false */
import React from "react"
import DocumentTitle from "react-document-title"
import { ACCOUNT_SETTINGS_PAGE_TITLE } from "../../../constants"
import { compose } from "redux"
import { connect } from "react-redux"

import { routes } from "../../../lib/urls"

import type { User } from "../../../flow/authTypes"

import { createStructuredSelector } from "reselect"
import { currentUserSelector } from "../../../lib/queries/users"

type Props = {
  currentUser: User
}

export class AccountSettingsPage extends React.Component<Props> {
  render() {
    const { currentUser } = this.props

    return (
      <DocumentTitle
        title={`${SETTINGS.site_name} | ${ACCOUNT_SETTINGS_PAGE_TITLE}`}
      >
        <>
          {currentUser ? (
            <div role="banner" className="std-page-header">
              <h1>{ACCOUNT_SETTINGS_PAGE_TITLE}</h1>
            </div>
          ) : null}

          <div className="std-page-body container auth-page">
            <div className="std-card std-card-auth">
              <div className="std-card-body my-account-page">
                <section className="email-section">
                  <h2>Email</h2>

                  <div className="row">
                    {currentUser ? currentUser.email : null}
                  </div>
                  <a
                    aria-label="change email"
                    className="btn btn-primary btn-gradient-red-to-blue"
                    href={routes.account.action.updateEmail}
                  >
                    Change Email
                  </a>
                </section>
                <hr />
                <section className="password-section">
                  <h2>Password</h2>
                  <a
                    aria-label="change password"
                    className="btn btn-primary btn-gradient-red-to-blue"
                    href={routes.account.action.updatePassword}
                  >
                    Change Password
                  </a>
                </section>
              </div>
            </div>
          </div>
        </>
      </DocumentTitle>
    )
  }
}

const mapStateToProps = createStructuredSelector({
  currentUser: currentUserSelector
})

export default compose(connect(mapStateToProps))(AccountSettingsPage)
