"""Additional write guard for AstrBot's Dashboard plugin-extension routes."""


def allow_dashboard_write(context, request) -> bool:
    """Accept only a verified, current Dashboard login for the configured account.

    The host must already have authenticated the request. Older hosts without
    equivalent credential metadata cannot safely authorize these writes.
    """
    try:
        import jwt
        from astrbot.core import DEMO_MODE

        username = request.username
        if DEMO_MODE is not False or not isinstance(username, str) or not username.strip() or username.startswith("api_key:"):
            return False
        dashboard = context.get_config()["dashboard"]
        secret = dashboard["jwt_secret"]
        if username != dashboard["username"] or not isinstance(secret, str) or not secret:
            return False
        # Official bridge uses Bearer; the host also accepts its login cookie.
        # Never fall through to a different credential after a failed check.
        auth = request.headers.get("Authorization", "").strip()
        if auth and not auth.startswith("Bearer "):
            return False
        if auth:
            token = auth.removeprefix("Bearer ").strip()
        else:
            if request.headers.get("X-API-Key") or request.query.get("api_key") or request.query.get("key"):
                return False
            token = request.cookies.get("astrbot_dashboard_jwt", "").strip()
        if not token or len(token) > 8192:
            return False
        claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["username", "exp"]})
        # AuthService.generate_jwt emits exactly these two shapes in v4.30.
        return (claims["username"] == username and type(claims["exp"]) is int and
                (set(claims) == {"username", "exp"} or
                 (set(claims) == {"username", "exp", "auth_source"} and claims["auth_source"] == "desktop")))
    except Exception:
        # Authentication is fail-closed; tokens, secrets and errors are not logged.
        return False
