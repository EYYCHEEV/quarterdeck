from __future__ import annotations

import approval_app
import approval_security
import captain_auth


def production_sign_in(state: approval_security.ApprovalState, authenticator: object) -> approval_app.CaptainSignIn:
    captain_auth._Installed.authority = None
    captain_auth.install(state, authenticator)
    return captain_auth
