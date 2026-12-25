"""Exercise Telegram file parsing and private temporary copies."""

import asyncio
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from custom_components.secretary import files, telegram_bot_api as api

PHOTO = api.File("large", "image/jpeg", "", 9)


class FileParsing(unittest.TestCase):
    def setUp(self):
        self.message = {"chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "message_id": 2}
        self.photo = {"photo": [
            {"file_id": "small", "width": 90, "height": 60, "file_size": 3},
            {"file_id": "large", "width": 900, "height": 600, "file_size": 9},
            {"file_id": "broken", "width": "9000", "height": 6000},
        ]}

    def parse(self, **fields):
        return api.parse_update({"message": {**self.message, **fields}}, allow_text=True, bot_id=9)

    def test_photo_uses_the_largest_size_with_its_caption(self):
        self.assertEqual(
            self.parse(**self.photo, caption="/start", media_group_id="album"),
            api.Incoming(1, "/start", message_id=2, media_group_id="album", files=(PHOTO,)),
        )
        self.assertIsNone(api.parse_update({"message": {**self.message, **self.photo}}))
        self.assertTrue(self.parse(**self.photo, forward_date=1).forwarded)

    def test_reply_keeps_its_own_file_and_the_quoted_one(self):
        quoted = {"message_id": 3, "caption": "Poster", **self.photo}
        document = {"file_id": "plan", "file_name": "plan.docx"}
        incoming = self.parse(document=document, reply_to_message=quoted)
        self.assertEqual(incoming.files, (api.File("plan", "docx", "plan.docx"),))
        self.assertEqual(incoming.reply_files, (PHOTO,))
        self.assertEqual((incoming.message_id, incoming.reply_to, incoming.reply_text), (2, 3, "Poster"))
        typed = self.parse(text="Who is it?", reply_to_message=quoted)
        self.assertEqual((typed.files, typed.reply_files, typed.message_id), ((), (PHOTO,), None))

    def test_other_and_malformed_files_are_unsupported(self):
        for fields in (
            {"photo": None}, {"photo": []}, {"photo": [{"file_id": 1, "width": 1, "height": 1}]},
            {"document": None}, {"document": {"file_name": "a.pdf"}},
            {"document": {"file_id": "x", "file_name": "old.doc", "mime_type": "application/msword"}},
            {"document": {"file_id": "x", "mime_type": "video/mp4"}, "animation": {"file_id": "x"}},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.parse(**fields, caption="private"), api.Incoming(1, "", unsupported=True))

    def test_representation_hides_file_details(self):
        self.assertNotIn("large", repr(self.parse(**self.photo)))


class LentFiles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(files.tempfile, "gettempdir", return_value=str(self.folder)))
        self.hass = NS(async_add_executor_job=asyncio.to_thread)

    async def test_copies_are_private_and_removed_after_a_failure(self):
        with self.assertRaisesRegex(RuntimeError, "model"):
            async with files.async_lend(self.hass, [(b"1", "image/png"), (b"2", "application/pdf")]) as rows:
                self.assertEqual([row["media_content_type"] for row in rows], ["image/png", "application/pdf"])
                keys = [row["media_content_id"].removeprefix("media-source://secretary/") for row in rows]
                paths = [files.lent_file(key)[0] for key in keys]
                self.assertEqual([path.name for path in paths], ["1.png", "2.pdf"])
                self.assertEqual([path.read_bytes() for path in paths], [b"1", b"2"])
                raise RuntimeError("model")
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual([files.lent_file(key) for key in keys], [None, None])

    async def test_cancelled_write_still_removes_the_copy(self):
        started, release = asyncio.Event(), threading.Event()
        loop, write = asyncio.get_running_loop(), files._write

        def slow(*args):
            loop.call_soon_threadsafe(started.set)
            release.wait(5)
            return write(*args)

        async def use():
            async with files.async_lend(self.hass, [(b"1", "image/png")]):
                self.fail("The turn was cancelled")

        with patch.object(files, "_write", slow):
            task = asyncio.create_task(use())
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(list(self.folder.iterdir()), [])

    async def test_total_size_is_shared_by_all_files(self):
        first = b"\xff\xd8\xff"
        with patch.object(files, "async_download_file", return_value=first) as download:
            rows, attachments = await files.async_read(
                self.hass, "token", (PHOTO, PHOTO), authorize=AsyncMock(),
            )
        self.assertEqual(attachments, [(first, "image/jpeg")] * 2)
        self.assertEqual(rows, [{"name": "photo", "attached": True}] * 2)
        limits = [call.kwargs["limit"] for call in download.await_args_list]
        self.assertEqual(limits, [files.FILE_BYTE_LIMIT, files.FILE_BYTE_LIMIT - 3])

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant")
    async def test_media_source_opens_only_lent_files_and_lists_nothing(self):
        from homeassistant.components.media_player import BrowseError
        from homeassistant.components.media_source import Unresolvable

        from custom_components.secretary.media_source import async_get_media_source

        source = await async_get_media_source(self.hass)
        root = await source.async_browse_media(NS(identifier=""))
        self.assertEqual((root.title, root.children), ("Secretary", []))
        async with files.async_lend(self.hass, [(b"1", "image/png")]) as (row,):
            key = row["media_content_id"].rpartition("/")[2]
            media = await source.async_resolve_media(NS(identifier=key))
            self.assertEqual((media.url, media.mime_type, media.path.read_bytes()), ("", "image/png", b"1"))
            with self.assertRaises(BrowseError):
                await source.async_browse_media(NS(identifier=key))
        with self.assertRaises(Unresolvable) as caught:
            await source.async_resolve_media(NS(identifier=key))
        self.assertNotIn(key, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
