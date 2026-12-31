// @flow
// Provides a standardized label component, mostly for the new card design.

import React from "react"

type CardLabelProps = {
  htmlFor: string,
  label: string,
  isRequired?: boolean,
  className?: string,
  id?: string,
  children?: React$Element<*>
}

const CardLabel = ({
  children,
  htmlFor,
  label,
  isRequired,
  className,
  id
}: CardLabelProps) => {
  let required = <></>

  if (isRequired) {
    required = (
      <span className="required" aria-hidden="true">
        *
      </span>
    )
  }

  return (
    <label className={className || "fw-bold"} htmlFor={htmlFor} id={id}>
      {label}
      {required}
      {children}
    </label>
  )
}

export default CardLabel
