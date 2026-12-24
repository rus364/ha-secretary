"""Bound decoded provider responses, including streamed and compressed data."""

import json

from .planner import Problem

_DEFAULT_LIMIT = 2 * 1024 * 1024


async def read_bytes(response, limit=_DEFAULT_LIMIT):
    result = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(result) + len(chunk) > limit:
            raise Problem("partial")
        result.extend(chunk)
    return bytes(result)


async def read_json(response, *, limit=_DEFAULT_LIMIT):
    return json.loads(await read_bytes(response, limit))
