// @flow
import React from "react"

import MixedLink from "./MixedLink"
import { routes } from "../lib/urls"

import type { User } from "../flow/authTypes"

type Props = {
  /* This is here for future use when we have custom profile avatars */
  currentUser: User,
  useScreenOverlay: boolean
}

const newDesktopMenuContainerProps = {
  className: "top-user-menu dropdown"
}

const desktopUListProps = {
  className: "dropdown-menu dropdown-menu-end"
}

const overlayListItemProps = {
  className: "mobile-dropdown-item"
}

const desktopListItemProps = {
  className: "dropdown-item"
}

type MenuChildProps = {
  container?: Object,
  ul?: Object,
  li?: Object
}

const UserMenu = ({ currentUser, useScreenOverlay }: Props) => {
  /* eslint-disable prefer-const */
  let menuChildProps: MenuChildProps
  let dropdownIdentifier = "dropdownMenuButton"
  const makeNavLink = (text: string) => {
    return useScreenOverlay ? (
      <span data-bs-target="#nav" data-bs-toggle="collapse">
        {text}
      </span>
    ) : (
      text
    )
  }
  menuChildProps = useScreenOverlay ?
    {
      li:                 overlayListItemProps,
      dropdownIdentifier: dropdownIdentifier.concat("Mobile")
    } :
    {
      container:          newDesktopMenuContainerProps,
      ul:                 desktopUListProps,
      li:                 desktopListItemProps,
      dropdownIdentifier: dropdownIdentifier.concat("Desktop")
    }
  return (
    <div {...(menuChildProps.container || {})}>
      <button
        className="dropdown-toggle user-menu-button"
        id={menuChildProps.dropdownIdentifier}
        data-bs-toggle="dropdown"
        aria-haspopup="true"
        aria-expanded="false"
        type="button"
      >
        {currentUser.name}
      </button>
      <ul
        {...(menuChildProps.ul || {})}
        aria-labelledby={menuChildProps.dropdownIdentifier}
      >
        <li {...(menuChildProps.li || {})}>
          {/* A full page load, so the server can redirect to MIT Learn */}
          <a href={routes.profile} aria-label="Profile">
            {makeNavLink("Profile")}
          </a>
        </li>
        {useScreenOverlay ? (
          <li {...(menuChildProps.li || {})}>
            {/* A full page load, so the server can redirect to MIT Learn */}
            <a href={routes.catalog} aria-label="Catalog">
              {makeNavLink("Catalog")}
            </a>
          </li>
        ) : null}
        <li {...(menuChildProps.li || {})}>
          {/* A full page load, so the server can redirect to MIT Learn */}
          <a href={routes.dashboard} aria-label="Dashboard">
            {makeNavLink("Dashboard")}
          </a>
        </li>
        <li {...(menuChildProps.li || {})}>
          {/* A full page load, so the server can redirect to MIT Learn */}
          <a href={routes.accountSettings} aria-label="Account">
            {makeNavLink("Account")}
          </a>
        </li>
        <li {...(menuChildProps.li || {})}>
          <MixedLink dest={routes.orderHistory} aria-label="Order History">
            {makeNavLink("Order History")}
          </MixedLink>
        </li>
        <li {...(menuChildProps.li || {})}>
          <a href={routes.logout} aria-label="Sign Out">
            Sign Out
          </a>
        </li>
      </ul>
    </div>
  )
}

export default UserMenu
