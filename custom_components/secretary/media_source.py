"""Let AI Task open the files of the current Telegram turn through the media source interface."""

from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import BrowseMediaSource, MediaSource, PlayMedia, Unresolvable

from .files import lent_file
from .planner import DOMAIN


async def async_get_media_source(hass):
    return SecretaryMediaSource(DOMAIN)


class SecretaryMediaSource(MediaSource):
    """Resolve only unguessable IDs that live for one model call and are never listed."""

    name = "Secretary"

    async def async_resolve_media(self, item):
        if (found := lent_file(item.identifier)) is None:
            raise Unresolvable("Unknown Secretary file")
        path, kind = found
        # Without a URL a browser or a media player cannot open the file.
        return PlayMedia("", kind, path=path)

    async def async_browse_media(self, item):
        if item.identifier:
            raise BrowseError("Unknown Secretary file")
        return BrowseMediaSource(
            domain=DOMAIN, identifier=None, media_class=MediaClass.APP, media_content_type="",
            title=self.name, can_play=False, can_expand=False, children=[],
        )
