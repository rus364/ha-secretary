"""Home Assistant Application Credentials with explicit, fail-closed issuer binding."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp import ClientTimeout
from homeassistant.components.application_credentials import (
    AuthImplementation,
    AuthorizationServer,
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    AbstractOAuth2Implementation,
    async_get_implementations,
    async_get_redirect_uri,
)

from .planner import DOMAIN, Problem
from .providers import (
    DEVICE,
    IDENTITY,
    DeviceChallenge,
    digest,
    identity,
    provider_binding,
    required_text,
    token_data,
)

SERVERS = {
    "google": AuthorizationServer(
        "https://accounts.google.com/o/oauth2/v2/auth",
        "https://oauth2.googleapis.com/token",
    ),
    "yandex": AuthorizationServer(
        "https://oauth.yandex.ru/authorize", "https://oauth.yandex.ru/token"
    ),
}

ERRORS = {
    "invalid_grant": "reauth_required",
    "invalid_token": "reauth_required",
    "invalid_client": "app_missing",
    "access_denied": "cancelled",
    "authorization_declined": "cancelled",
    "authorization_pending": "pending",
    "slow_down": "slow_down",
    "expired_token": "expired",
    "code_expired": "expired",
    "invalid_scope": "invalid_scope",
}


class Application(AbstractOAuth2Implementation):
    """Keep HA's signed callback and session persistence, constrain all HTTP targets."""

    def __init__(self, hass, auth_domain, credential):
        self._hass = hass
        self._domain = auth_domain
        self._credential = credential
        self.provider = provider_binding(credential.name)
        self.application_id = digest(credential.client_id)

    @property
    def domain(self) -> str:
        return self._domain

    @property
    def name(self) -> str:
        return self._credential.name or "Secretary"

    async def async_generate_authorize_url(self, flow_id: str) -> str:
        if self.provider != "google":
            raise Problem("mismatch")
        implementation = AuthImplementation(
            self._hass, self.domain, self._credential, SERVERS["google"]
        )
        return await implementation.async_generate_authorize_url(flow_id)

    def holds(self, client_id: str, client_secret: str) -> bool:
        """Compare without handing the saved values out."""
        saved = self._credential
        return (saved.client_id, saved.client_secret) == (client_id, client_secret)

    async def google_url(self, flow_id: str, scopes: list[str]) -> tuple[str, str]:
        url = await self.async_generate_authorize_url(flow_id)
        query = parse_qs(urlsplit(url).query)
        extra = urlencode(
            {
                "scope": " ".join(scopes),
                "access_type": "offline",
                "prompt": "select_account consent",
            }
        )
        return url + "&" + extra, query["redirect_uri"][0]

    async def _request(self, method: str, url: str, **kwargs) -> dict[str, Any]:
        session = async_get_clientsession(self._hass)
        try:
            async with session.request(
                method,
                url,
                timeout=ClientTimeout(total=20),
                allow_redirects=False,
                **kwargs,
            ) as response:
                if method == "GET" and response.status == 403 and self.provider == "yandex":
                    # The token is valid, but an organization can forbid external apps.
                    raise Problem("app_blocked")
                if method == "GET" and response.status in (401, 403):
                    raise Problem("reauth_required")
                if response.status >= 500 or response.status == 429:
                    raise Problem("unavailable")
                result = await response.json(content_type=None)
                if not isinstance(result, dict):
                    raise Problem("invalid_response")
                if "error" in result:
                    raise Problem(ERRORS.get(result["error"], "invalid_response"))
                if response.status != 200:
                    raise Problem("invalid_response")
                return result
        except Problem:
            raise
        except Exception:
            # Transport and decoder exceptions may contain request or response data.
            raise Problem("unavailable") from None

    async def start_device(self, scopes: list[str]) -> DeviceChallenge:
        if self.provider != "yandex":
            raise Problem("mismatch")
        scope = " ".join(scopes)
        response = await self._request(
            "POST",
            DEVICE,
            data={"client_id": self._credential.client_id, "scope": scope},
        )
        return DeviceChallenge.start(response, requested_scope=scope)

    async def _request_token(self, form):
        if self.provider not in SERVERS:
            raise Problem("app_missing")
        return await self._request(
            "POST",
            SERVERS[self.provider].token_url,
            data={
                **form,
                "client_id": self._credential.client_id,
                "client_secret": self._credential.client_secret,
            },
        )

    async def poll_device(self, challenge: DeviceChallenge):
        if self.provider != "yandex":
            raise Problem("mismatch")
        try:
            response = await self._request_token(challenge.poll())
        except Problem as err:
            if str(err) != "slow_down":
                raise
            challenge.slow_down()
            raise Problem("pending") from None
        return challenge.token(response)

    async def async_resolve_external_data(self, external_data):
        if self.provider != "google":
            raise Problem("mismatch")
        response = await self._request_token(
            {
                "grant_type": "authorization_code",
                "code": external_data["code"],
                "redirect_uri": external_data["redirect_uri"],
            }
        )
        return token_data(response)

    async def _async_refresh_token(self, token):
        response = await self._request_token(
            {
                "grant_type": "refresh_token",
                "refresh_token": required_text(token.get("refresh_token"), "expired"),
            }
        )
        return token_data(response, token)

    async def verify(self, token):
        if self.provider not in IDENTITY:
            raise Problem("app_missing")
        scheme = "Bearer" if self.provider == "google" else "OAuth"
        result = await self._request(
            "GET",
            IDENTITY[self.provider],
            headers={"Authorization": f"{scheme} {token['access_token']}"},
        )
        return identity(self.provider, self._credential.client_id, result)


async def async_get_auth_implementation(hass, auth_domain, credential):
    """HA also enumerates unlabelled credentials. Leave those inert."""
    return Application(hass, auth_domain, credential)


async def applications(hass, provider: str) -> dict[str, Application]:
    """Offer only credentials whose prefix binds them to this provider."""
    try:
        implementations = await async_get_implementations(hass, DOMAIN)
    except Exception:
        raise Problem("app_missing") from None
    return {
        key: app
        for key, app in implementations.items()
        if isinstance(app, Application) and app.provider == provider
    }


def redirect_uri(hass) -> str:
    """The address Home Assistant will send to Google, for registration there."""
    try:
        return async_get_redirect_uri(hass)
    except RuntimeError:
        # No frontend request to derive the address from. Sign-in needs one as well.
        raise Problem("unavailable") from None


async def register(
    hass, provider: str, client_id: str, client_secret: str
) -> tuple[str, Application]:
    """Save an app in Application Credentials, bound to the provider the user chose."""
    try:
        saved = len(await applications(hass, provider))
        name = f"{provider}:home" + (f" {saved + 1}" if saved else "")
        await async_import_client_credential(
            hass, DOMAIN, ClientCredential(client_id, client_secret, name),
            f"{DOMAIN}_{provider}_{digest(client_id)}",
        )
        apps = await applications(hass, provider)
    except Exception:
        # Validation errors can quote the submitted secret.
        raise Problem("credential_not_saved") from None
    for key, app in apps.items():
        if app.holds(client_id, client_secret):
            return key, app
    # Home Assistant silently keeps an existing credential with the same client ID.
    raise Problem("credential_exists")


async def resolve(hass, data) -> Application:
    apps = await applications(hass, data["provider"])
    app = apps.get(data.get("auth_implementation"))
    if not app or app.application_id != data.get("application_id"):
        raise Problem("app_missing")
    return app
