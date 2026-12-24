"""Bound provider responses and prevent replay of non-repeatable requests."""

import json

from .planner import Problem

_DEFAULT_LIMIT = 2 * 1024 * 1024


def single_attempt():
    """Allow one send even if aiohttp retries after a disconnect."""
    sent = False

    async def once(request, handler):
        nonlocal sent
        if sent:
            raise Problem("unavailable")
        sent = True
        return await handler(request)

    return {"middlewares": (once,)}


async def read_bytes(response, limit=_DEFAULT_LIMIT):
    result = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(result) + len(chunk) > limit:
            raise Problem("partial")
        result.extend(chunk)
    return bytes(result)


async def read_json(response, *, limit=_DEFAULT_LIMIT):
    return json.loads(await read_bytes(response, limit))
