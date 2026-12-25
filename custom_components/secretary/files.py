"""Load the files of one owner turn and lend them to AI Task."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
import os
from pathlib import Path
import secrets
import shutil
import tempfile

from . import documents
from .planner import DOMAIN, Problem
from .telegram_bot_api import FILE_BYTE_LIMIT, async_download_file

_TEXT_LIMIT = 40000
_SUFFIXES = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "application/pdf": ".pdf",
}
# Random IDs of the files that an AI Task call can open right now.
_LENT: dict[str, tuple[Path, str]] = {}


class FileError(Problem):
    """Name the notice for a file that Secretary could not read."""


def lent_file(key: str) -> tuple[Path, str] | None:
    return _LENT.get(key)


def label(file) -> str:
    """Name a file for the model. A photo has no name of its own."""
    return "".join(char for char in file.name if char.isprintable())[:120] or (
        "photo" if file.kind.startswith("image/") else file.kind
    )


async def async_read(hass, token, files, *, authorize) -> tuple[list[dict], list[tuple[bytes, str]]]:
    """Return a description of each file and the files that the model reads itself."""
    if sum(file.file_size or 0 for file in files) > FILE_BYTE_LIMIT:
        raise FileError("watch_file_too_large")
    rows, attachments, left = [], [], FILE_BYTE_LIMIT
    texts = sum(not documents.is_attachment(file.kind) for file in files)
    for file in files:
        await authorize()
        try:
            data = await async_download_file(hass, token, file.file_id, limit=left)
        except Problem as err:
            raise FileError(
                "watch_file_too_large" if str(err) == "too_large" else "watch_file_unavailable"
            ) from None
        left -= len(data)
        if documents.is_attachment(file.kind):
            if (kind := documents.attachment_type(data)) is None:
                raise FileError("watch_file_unreadable")
            attachments.append((data, kind))
            rows.append({"name": label(file), "attached": True})
            continue
        try:
            text, cut = await hass.async_add_executor_job(
                documents.extract_text, file.kind, data, _TEXT_LIMIT // texts,
            )
        except Problem:
            raise FileError("watch_file_unreadable") from None
        rows.append({"name": label(file), "text": text, **({"truncated": True} if cut else {})})
    await authorize()
    return rows, attachments


def _folder(key) -> Path:
    return Path(tempfile.gettempdir()) / f"{DOMAIN}-{key}"


def _write(key, attachments) -> list[tuple[Path, str]]:
    folder = _folder(key)
    folder.mkdir(mode=0o700)
    paths = []
    for number, (data, kind) in enumerate(attachments, 1):
        path = folder / f"{number}{_SUFFIXES[kind]}"
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(data)
        paths.append((path, kind))
    return paths


def _remove(key) -> None:
    shutil.rmtree(_folder(key), ignore_errors=True)


@asynccontextmanager
async def async_lend(hass, attachments):
    """Keep private temporary copies only while the model works."""
    if not attachments:
        yield []
        return
    folder, keys = secrets.token_hex(16), []
    job = asyncio.ensure_future(hass.async_add_executor_job(partial(_write, folder, attachments)))
    try:
        rows = []
        for path, kind in await asyncio.shield(job):
            key = secrets.token_hex(32)
            _LENT[key] = path, kind
            keys.append(key)
            rows.append({"media_content_id": f"media-source://{DOMAIN}/{key}", "media_content_type": kind})
        yield rows
    finally:
        for key in keys:
            del _LENT[key]
        # A cancelled turn must not leave a file that is still being written.
        await asyncio.gather(job, return_exceptions=True)
        await hass.async_add_executor_job(_remove, folder)
