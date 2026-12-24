"""Provider contracts shared by setup, refresh, diagnostics and read adapters."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from .planner import Problem, address, literal_address
from .settings import PROVIDERS, Account

GOOGLE = "https://www.googleapis.com/auth/"
VERIFY = "https://oauth.yandex.ru/device"
# Yandex documents the first address and returns the second, which redirects to it.
VERIFY_ALIASES = {VERIFY, "https://ya.ru/device"}
DEVICE = "https://oauth.yandex.ru/device/code"
CARD = "CardDAV"
EMAIL = "login:email"
# One mailbox answers on all of these domains, and treats dots and hyphens alike.
YANDEX_DOMAINS = {f"yandex.{zone}" for zone in ("ru", "com", "by", "kz", "ua", "uz")} | {"ya.ru"}
IDENTITY = {
    "google": "https://openidconnect.googleapis.com/v1/userinfo",
    "yandex": "https://login.yandex.ru/info?format=json",
}


@dataclass(frozen=True)
class Operation:
    feature: str
    google: str
    yandex: str | None
    write: bool = False


OPERATIONS = {
    "calendar_list": Operation(
        "calendars", GOOGLE + "calendar.calendarlist.readonly", "calendar:calendars.read"
    ),
    "calendar_read": Operation(
        "calendars", GOOGLE + "calendar.events.readonly", "calendar:events.read"
    ),
    "free_busy": Operation(
        "calendars", GOOGLE + "calendar.events.freebusy", "calendar:free_busy.read"
    ),
    "calendar_write": Operation(
        "calendars", GOOGLE + "calendar.events", "calendar:events.write", True
    ),
    "contacts_read": Operation("contacts", GOOGLE + "contacts.readonly", CARD),
    "contacts_write": Operation("contacts", GOOGLE + "contacts", CARD, True),
    "directory_read": Operation("contacts", GOOGLE + "directory.readonly", None),
    "mail_read": Operation("mail", GOOGLE + "gmail.readonly", "mail:imap_ro"),
    "mail_send": Operation("mail", GOOGLE + "gmail.send", "mail:smtp", True),
    "tasks_read": Operation("tasks", GOOGLE + "tasks.readonly", None),
    "tasks_write": Operation("tasks", GOOGLE + "tasks", None, True),
}


def provider_binding(name: str | None) -> str | None:
    """The owner explicitly labels the Application Credential in HA."""
    prefix, _, label = (name or "").partition(":")
    return prefix if prefix in PROVIDERS and label.strip() else None


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def available(profile: Account) -> tuple[str, ...]:
    return tuple(
        name
        for name, op in OPERATIONS.items()
        if op.feature in profile.features and getattr(op, profile.provider)
    )


def scopes(provider: str, selected: list[str], *, caldav: bool = False) -> list[str]:
    """Request only the chosen operations and enough identity for their protocols.

    CalDAV uses an app password, so it needs the verified address but no calendar scope.
    """
    required = {"openid" if provider == "google" else "login:info"}
    for name in selected:
        op = OPERATIONS[name]
        scope = getattr(op, provider)
        if not scope:
            raise Problem("unsupported")
        if caldav and provider == "yandex" and op.feature == "calendars":
            required.add(EMAIL)
            continue
        if provider == "yandex" and (
            (name == "calendar_write" and "free_busy" in selected)
            or op.feature in ("mail", "contacts")
        ):
            required.add(EMAIL)
        if scope != CARD:
            required.add(scope)
    if provider == "google":
        for broad in ("calendar.events", "contacts", "tasks"):
            if GOOGLE + broad in required:
                required.discard(GOOGLE + broad + ".readonly")
    return sorted(required)


def organizer_key(binding: str, email: str) -> str:
    """Bind a creation to one canonical organizer without retaining the address."""
    return digest(binding + "\n" + address(email))


def yandex_mailbox(email: str) -> tuple[str, str]:
    """Comparison key for the addresses of one Yandex mailbox."""
    local, _, domain = address(email).partition("@")
    if domain in YANDEX_DOMAINS:
        return local.replace(".", "-"), "yandex"
    return local, domain


def uses_passwords(data: Mapping[str, Any]) -> bool:
    """A Yandex account signed in with app passwords has no OAuth token or application."""
    return data.get("sign_in") == "passwords"


def password_session(login: str) -> tuple[str, dict[str, Any]]:
    """Identity and saved fields of a Yandex account without OAuth.

    The scopes stand for the address the owner entered. Each feature still needs a
    verified password, see permissions.
    """
    login = literal_address(login)
    return "yandex:" + digest("login:" + "@".join(yandex_mailbox(login))), {
        "sign_in": "passwords",
        "calendar_route": "caldav",
        "login": login,
        "token": {"scope": f"{EMAIL} login:info"},
    }


def mail_credential(data: Mapping[str, Any]) -> str:
    return data["mail_password"] if uses_passwords(data) else data["token"]["access_token"]


def uses_caldav(data: Mapping[str, Any]) -> bool:
    """The saved choice decides. Without an app password CalDAV stays off."""
    return data.get("calendar_route") == "caldav"


def permissions(data: Mapping[str, Any], email: str | None) -> list[str]:
    """Limit normalized provider grants to selected operations and verified contacts."""
    provider = data["provider"]
    granted = set(data["token"].get("scope", "").split())
    if provider == "google":
        for broad in ("calendar.events", "contacts", "tasks"):
            if GOOGLE + broad in granted:
                granted.add(GOOGLE + broad + ".readonly")
    elif provider == "yandex":
        granted.discard(CARD)
        if email and data.get("contacts_password") and data.get("contacts_user") == digest(email):
            granted.add(CARD)
        if uses_caldav(data):
            scopes = {op.yandex for op in OPERATIONS.values() if op.feature == "calendars"}
            granted.difference_update(scopes)
            # Local checks have no address. Provider calls always compare the verified one.
            if EMAIL in granted and data.get("calendar_password") and (
                email is None or data.get("calendar_user") == digest(email)
            ):
                granted.update(scopes)
        if uses_passwords(data) and data.get("mail_password") and (
            email and data.get("mail_user") == digest(email)
        ):
            granted.update({"mail:imap_ro", "mail:smtp"})
        if not email:
            granted.difference_update({"mail:imap_ro", "mail:smtp"})
    return [
        name
        for name, op in OPERATIONS.items()
        if name in data["operations"] and getattr(op, provider) in granted
        and (name != "contacts_write" or "contacts_read" in data["operations"])
    ]


def required_text(value: object, error: str = "invalid_response") -> str:
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise Problem(error)
    return value


def lifetime(value: object) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError, OverflowError):
        raise Problem("invalid_response") from None
    if seconds <= 0:
        raise Problem("expired")
    if seconds > 2**32:
        raise Problem("invalid_response")
    return seconds


def token_data(
    result: Mapping[str, Any], previous: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Keep only session fields. Refresh may omit unchanged grants and refresh token."""
    old = previous or {}
    seconds = lifetime(result.get("expires_in"))
    scope = result.get("scope", old.get("scope", ""))
    token = {
        "access_token": required_text(result.get("access_token")),
        "expires_in": seconds,
        "expires_at": time.time() + seconds,
        "scope": scope if isinstance(scope, str) else "",
    }
    if refresh := result.get("refresh_token", old.get("refresh_token")):
        token["refresh_token"] = required_text(refresh)
    return token


def validate_session(token: object) -> None:
    if not isinstance(token, Mapping):
        raise Problem("reauth_required")
    required_text(token.get("access_token"), "reauth_required")
    expires = token.get("expires_at")
    if (
        not isinstance(expires, (int, float))
        or not math.isfinite(expires)
        or not isinstance(token.get("scope"), str)
    ):
        raise Problem("reauth_required")
    if expires <= time.time() + 30 and not token.get("refresh_token"):
        raise Problem("expired")


def identity(
    provider: str, client_id: str, info: Mapping[str, Any]
) -> tuple[str, str | None]:
    """Use only the fixed provider's authenticated userinfo response."""
    if provider == "google":
        subject = required_text(info.get("sub"), "identity_error")
        email = None
    else:
        if info.get("client_id") != client_id:
            raise Problem("identity_error")
        subject = required_text(info.get("id"), "identity_error")
        email = info.get("default_email")
        if not isinstance(email, str) or not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
            email = None
    return provider + ":" + digest(subject), email


def callback_code(
    data: Mapping[str, Any], flow_id: str, redirect: str, deadline: float
) -> str:
    """HA checks the state signature. Bind its decoded payload to this browser flow."""
    if time.monotonic() >= deadline:
        raise Problem("expired")
    if "error" in data:
        raise Problem("cancelled")
    state = data.get("state")
    if (
        not isinstance(state, Mapping)
        or state.get("flow_id") != flow_id
        or state.get("redirect_uri") != redirect
        or data.get("iss", "https://accounts.google.com") != "https://accounts.google.com"
    ):
        raise Problem("mismatch")
    return required_text(data.get("code"), "mismatch")


@dataclass(repr=False)
class DeviceChallenge:
    """Poll on explicit submission only, enforcing the provider's minimum interval."""

    code: str
    user_code: str
    deadline: float
    interval: int
    next_poll: float
    requested_scope: str

    @classmethod
    def start(
        cls, response: Mapping[str, Any], *, requested_scope: str
    ) -> DeviceChallenge:
        if response.get("verification_url") not in VERIFY_ALIASES:
            raise Problem("mismatch")
        user_code = required_text(response.get("user_code"))
        if not re.fullmatch(r"[A-Za-z0-9-]{1,32}", user_code):
            raise Problem("invalid_response")
        interval = lifetime(response.get("interval", 5))
        now = time.monotonic()
        return cls(
            required_text(response.get("device_code")),
            user_code,
            now + lifetime(response.get("expires_in")),
            interval,
            now + interval,
            requested_scope,
        )

    def poll(self) -> dict[str, str]:
        now = time.monotonic()
        if now >= self.deadline:
            raise Problem("expired")
        if now < self.next_poll:
            raise Problem("pending")
        self.next_poll = now + self.interval
        return {"grant_type": "device_code", "code": self.code}

    def token(self, response: Mapping[str, Any]) -> dict[str, Any]:
        """Yandex omits scope when it grants all mandatory scopes for this code."""
        if "scope" not in response:
            response = {**response, "scope": self.requested_scope}
        return token_data(response)

    def slow_down(self) -> None:
        self.interval += 5
        self.next_poll = time.monotonic() + self.interval
