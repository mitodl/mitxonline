import "core-js/stable"
import "regenerator-runtime/runtime"
import React from "react"
import ReactDOM from "react-dom"
import { Provider } from "react-redux"
import { AppContainer } from "react-hot-loader"

import configureStore from "../store/configureStore"
import { AppTypeContext, MIXED_APP_CONTEXT } from "../contextDefinitions"
import HeaderApp from "../containers/HeaderApp"
// Object.entries polyfill
import entries from "object.entries"

if (!Object.entries) {
  entries.shim()
}

const store = configureStore()

const rootEl = document.getElementById("header")

ReactDOM.render(
  <AppContainer>
    <Provider store={store}>
      <AppTypeContext.Provider value={MIXED_APP_CONTEXT}>
        <HeaderApp />
      </AppTypeContext.Provider>
    </Provider>
  </AppContainer>,
  rootEl
)
