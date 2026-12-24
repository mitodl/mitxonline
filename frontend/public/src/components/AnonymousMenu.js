// @flow
import React from "react"

import MixedLink from "./MixedLink"
import { routes } from "../lib/urls"

type Props = {
  mobileView: boolean
}

const AnonymousMenu = ({ mobileView }: Props) => {
  const identifierPostfix = mobileView ? "Mobile" : "Desktop"
  const makeNavLink = (text: string) => {
    return mobileView ? (
      <span data-bs-target="#nav" data-bs-toggle="collapse">
        {text}
      </span>
    ) : (
      text
    )
  }
  return (
    <ul>
      <li>
        {/* A full page load, so the server can redirect to MIT Learn */}
        <a
          id="catalog"
          href={routes.catalog}
          className="top-nav-link"
          aria-label="Catalog"
        >
          {makeNavLink("Catalog")}
        </a>
      </li>
      <li>
        <MixedLink
          id={"login".concat(identifierPostfix)}
          dest={routes.apiGatewayLogin}
          className="simple"
          aria-label="Login"
        >
          {makeNavLink("Login")}
        </MixedLink>
      </li>
    </ul>
  )
}

export default AnonymousMenu
