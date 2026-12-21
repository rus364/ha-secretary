"""Bound decoded provider responses, including streamed and compressed data."""

import json

from .planner import Problem


async def read_bytes(response, limit=2 * 1024 * 1024):
    result = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(result) + len(chunk) > limit:
            raise Problem("partial")
        result.extend(chunk)
    return bytes(result)


async def read_json(response):
    return json.loads(await read_bytes(response))
