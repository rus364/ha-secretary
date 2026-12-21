"""One Home Assistant credential store, two distinct OAuth issuers."""

from homeassistant.components.application_credentials import (
    AuthImplementation,
    AuthorizationServer,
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


async def async_get_auth_implementation(hass, auth_domain, credential):
    # Never use a client secret with the other provider's token endpoint.
    provider = (
        "google"
        if credential.client_id.endswith(".apps.googleusercontent.com")
        else "yandex"
    )
    return AuthImplementation(hass, auth_domain, credential, SERVERS[provider])
