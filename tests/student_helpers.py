"""Helpers for tests of the student sign-in (student_session, OAuth nonce)."""

def adopt_cookies(request, response):
    """
    Give a Starlette Request the cookies a response has just set, as the
    browser would on its next request (the OAuth nonce of a sign-in started
    by /start, a student_session issued by the callback).
    """
    from http.cookies import SimpleCookie

    jar = dict(request.cookies)
    for name, value in response.headers.items():
        if name.lower() != "set-cookie":
            continue
        parsed = SimpleCookie()
        parsed.load(value)
        for key, morsel in parsed.items():
            jar[key] = morsel.value
    header = "; ".join(f"{k}={v}" for k, v in jar.items())
    request.scope["headers"] = [h for h in request.scope["headers"] if h[0] != b"cookie"]
    request.scope["headers"].append((b"cookie", header.encode("latin-1")))
    # Starlette caches both on first access.
    for cached in ("_cookies", "_headers"):
        if hasattr(request, cached):
            delattr(request, cached)
    return request


def student_session_request(username="student1", path="/join"):
    """A Request carrying a valid student_session cookie."""
    import main as main_module
    from starlette.requests import Request

    cookie = main_module._build_student_session(username)
    scope = {
        "type": "http", "method": "GET", "path": path,
        "headers": [(b"cookie", f"student_session={cookie}".encode())],
        "client": ("127.0.0.1", 12345),
    }
    request = Request(scope, lambda: None)
    request.state.view_rate_limit = None
    return request
