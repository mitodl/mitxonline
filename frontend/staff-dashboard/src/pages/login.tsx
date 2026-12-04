import { useEffect, useState } from "react";
import { Button, Result } from "antd";
import axios from "axios";

import { logOutOfMitxOnline } from "hooks/useAuthProvider";
import { mitxOnlineUrl } from "utils";

type SignedInUser = { email?: string };
// "checking" until users/me answers; "signin" sends the visitor to sign in
type LoginState = "checking" | "signin" | "error" | SignedInUser;

export default function LoginPage() {
  const [state, setState] = useState<LoginState>("checking");

  useEffect(() => {
    axios
      .get("v0/users/me", { baseURL: DATASOURCES_CONFIG.mitxOnline })
      .then(({ data }) => {
        // The auth check sends a signed-in user without staff access here too.
        // Signing in again would return them straight to the dashboard and
        // loop, so tell them instead.
        const signedInWithoutStaff =
          data && data.is_authenticated && !data.is_staff && !data.is_superuser;
        setState(signedInWithoutStaff ? data : "signin");
      })
      // users/me answers anonymous visitors with a 200, so a failure says
      // nothing about who this is; redirecting could loop the same way.
      .catch(() => setState("error"));
  }, []);

  useEffect(() => {
    if (state === "signin") {
      document.location = mitxOnlineUrl("/login/?next=/staff-dashboard/");
    }
  }, [state]);

  if (state === "error") {
    return (
      <Result
        status="error"
        title="Couldn't check your account"
        subTitle="Something went wrong while checking your account. Try again in a moment."
        extra={
          <Button type="primary" onClick={() => window.location.reload()}>
            Try again
          </Button>
        }
      />
    );
  }

  if (typeof state === "object") {
    return (
      <Result
        status="403"
        title="No staff access"
        subTitle={`${state.email || "This account"} isn't a staff account, so it can't use the staff dashboard.`}
        extra={
          <Button type="primary" onClick={logOutOfMitxOnline}>
            Log out
          </Button>
        }
      />
    );
  }

  return <>Please wait while we redirect you to the sign in page...</>;
}
