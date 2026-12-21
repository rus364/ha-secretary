"""Local image for the public Yandex verification page."""

from functools import lru_cache
from io import BytesIO

import segno
from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .providers import VERIFY


@lru_cache(maxsize=1)
def public_qr() -> bytes:
    output = BytesIO()
    segno.make_qr(VERIFY).save(output, kind="png", scale=6)
    return output.getvalue()


class DevicePage(HomeAssistantView):
    """A constant resource with no parameters or account state."""

    url = "/api/secretary/device.png"
    name = "api:secretary:device"
    requires_auth = False

    def __init__(self, hass):
        self._hass = hass

    async def get(self, request):
        png = await self._hass.async_add_executor_job(public_qr)
        return web.Response(body=png, content_type="image/png")
