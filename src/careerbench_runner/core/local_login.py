"""No-login mode: on a runner only this machine can reach, browsers are signed in as an admin.

It replaces the setup page and the password on a laptop. It applies only when all of these hold:

- ``DEBUG`` is on, so never with the production settings and never under the test runner;
- ``LOCAL_NO_LOGIN`` is on (the default);
- docker compose publishes the port on a loopback address (``CAREERBENCH_BIND_HOST``), so no
  other device can connect;
- the request is addressed to ``localhost`` or a loopback IP, so a tunnel or proxy that forwards
  a public name to this machine (ngrok, Tailscale Serve) still gets the login page.

The API is unaffected: it authenticates with runner API keys, never with the login.
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpRequest

LOCAL_ADMIN_EMAIL = "admin@localhost"


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback


def no_login_enabled() -> bool:
    if not settings.DEBUG:
        return False
    if not settings.LOCAL_NO_LOGIN:
        return False
    return is_loopback(settings.BIND_HOST)


def no_login_applies(request: HttpRequest) -> bool:
    if not no_login_enabled():
        return False
    # urlsplit drops the port and the brackets around an IPv6 address.
    hostname = urlsplit("//" + request.get_host()).hostname or ""
    return is_loopback(hostname)


def fetch_local_admin():
    """The built-in admin, created on first use. It has no usable password, so it can't log in any other way."""
    user, created = get_user_model().objects.get_or_create(
        email=LOCAL_ADMIN_EMAIL, defaults={"is_staff": True, "is_superuser": True}
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    return user


class LocalNoLoginMiddleware:
    """Signs anonymous requests in as the built-in admin for that request only.

    Nothing goes in the session, so turning the mode off (or changing the bind host) takes
    effect on the next request, and no CSRF token is rotated under a form being submitted.
    """

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated and no_login_applies(request):
            local_admin = fetch_local_admin()
            # Deactivated in /admin/: the request stays anonymous, like any inactive user's.
            if local_admin.is_active:
                request.user = local_admin
        return self.get_response(request)
