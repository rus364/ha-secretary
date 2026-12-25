"""Exercise Telegram voice transport and speech recognition with synthetic input."""

import asyncio
from contextlib import asynccontextmanager
from importlib.util import find_spec
import json
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.secretary import telegram_bot_api as api, voice
from custom_components.secretary.planner import Problem
from custom_components.secretary.settings import WatchConfig

telegram_post = api._post
TOKEN = "0:offline_fixture"
NOTE = api.Voice("sample_voice", 1, None)
OGG = b"sample OGG"
PCM = b"sample PCM"

HAS_HA = find_spec("homeassistant") is not None
if HAS_HA:
    from homeassistant.components import stt

    class SpeechEntity(stt.SpeechToTextEntity):
        supported_languages = ["en-GB", "en-US", "ru-RU"]
        supported_formats = [stt.AudioFormats.OGG]
        supported_codecs = [stt.AudioCodecs.OPUS]
        supported_bit_rates = [stt.AudioBitRates.BITRATE_16]
        supported_sample_rates = [stt.AudioSampleRates.SAMPLERATE_48000]
        supported_channels = [stt.AudioChannels.CHANNEL_MONO]

        def async_write_ha_state(self):
            pass

        async def async_process_audio_stream(self, metadata, stream):
            return await self.recognize(metadata, [chunk async for chunk in stream])


class VoiceParsing(unittest.TestCase):
    def setUp(self):
        self.message = {
            "chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "message_id": 2,
            "voice": {"file_id": "sample_voice", "duration": 1},
        }

    def parse(self, **overrides):
        return api.parse_update({"message": {**self.message, **overrides}}, allow_text=True, bot_id=9)

    def test_voice_keeps_ids_quote_and_forward_provenance(self):
        self.assertIsNone(api.parse_update({"message": self.message}))
        self.assertEqual(self.parse(), api.Incoming(1, "", message_id=2, voice=NOTE))
        incoming = self.parse(
            text="/secretary", forward_origin={"type": "user"},
            reply_to_message={"message_id": 3, "text": "Approval", "from": {"id": 9, "is_bot": True}},
        )
        self.assertEqual(incoming, api.Incoming(
            1, "", message_id=2, reply_to=3, reply_text="Approval",
            forwarded=True, reply_from_bot=True, voice=NOTE,
        ))
        self.assertIsNone(self.parse(chat={"id": 1, "type": "group"}))
        self.assertIsNone(self.parse(**{"from": {"id": 3}}))

    def test_malformed_voice_and_other_media_are_unsupported(self):
        data = self.message["voice"]
        rows = [None, [], {}, *(
            {**data, key: invalid} for key, invalid in (
                ("file_id", ""), ("file_id", 1), ("duration", True), ("duration", "1"),
                ("duration", -1), ("file_size", False), ("file_size", None), ("file_size", -1),
            )
        )]
        for row in rows:
            with self.subTest(row=row):
                self.assertEqual(
                    self.parse(voice=row), api.Incoming(1, "", unsupported=True),
                )
        self.assertIsNone(self.parse(message_id=True))
        del self.message["voice"]
        self.assertEqual(self.parse(audio=data), api.Incoming(1, "", unsupported=True))
        self.assertIsNone(api.parse_update({"message": {**self.message, "audio": data}}))

    def test_voice_settings_keep_older_options_and_validate_named_entities(self):
        self.assertEqual(WatchConfig.from_options({}).voice, "automatic")
        for value in ("automatic", "off", "stt.synthetic"):
            self.assertEqual(WatchConfig.from_options({"voice": value}).voice, value)
        for value in (None, "tts.synthetic", "stt.", [], "stt.demo/other"):
            self.assertIsNone(WatchConfig.from_options({"voice": value}))


class VoiceDownload(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = "voice/file_1.oga"
        self.info = {"file_path": self.path}
        self.status = 200
        self.body = OGG
        self.content_length = None
        self.limit = api.FILE_BYTE_LIMIT
        self.post = self.enterContext(patch.object(api, "_post", return_value=self.info))
        self.get = Mock(side_effect=self.response)
        self.enterContext(patch.object(api, "_session", return_value=NS(get=self.get)))
        self.enterContext(patch.object(api, "_timeout", side_effect=lambda wait: NS(total=wait + 10)))
        self.hass = NS()

    @asynccontextmanager
    async def response(self, url, **kwargs):
        async def chunks(_size):
            if isinstance(self.body, Exception):
                raise self.body
            if self.body is None:
                await asyncio.Event().wait()
            yield self.body

        yield NS(status=self.status, content_length=self.content_length, content=NS(iter_chunked=chunks))

    async def download(self):
        return await api.async_download_file(self.hass, TOKEN, NOTE.file_id, limit=self.limit)

    async def test_get_file_and_download_without_redirects(self):
        self.assertEqual(await self.download(), OGG)
        self.post.assert_awaited_once_with(self.hass, TOKEN, "getFile", {"file_id": NOTE.file_id})
        args, options = self.get.call_args
        self.assertEqual(args, (f"https://api.telegram.org/file/bot{TOKEN}/{self.path}",))
        self.assertFalse(options["allow_redirects"])
        self.assertGreater(options["timeout"].total, 0)
        self.status = 302
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.download()

    async def test_unsafe_paths_never_reach_the_download(self):
        for path in ("https://other/file", "//other/file", "/voice/file", "voice//file", "voice/../file",
                     "voice/./file", "voice/file?query", "voice/file#fragment", "voice/file\n",
                     "voice/%2e%2e/file", "voice\\file", "voice/file\x00"):
            with self.subTest(path=path):
                self.info["file_path"] = path
                with self.assertRaisesRegex(Problem, "^unavailable$"):
                    await self.download()
        self.get.assert_not_called()

    async def test_advertised_and_streamed_sizes_are_bounded(self):
        self.limit = len(OGG)
        self.info["file_size"] = len(OGG) + 1
        with self.assertRaisesRegex(Problem, "^too_large$"):
            await self.download()
        self.get.assert_not_called()
        del self.info["file_size"]
        self.content_length = len(OGG) + 1
        with self.assertRaisesRegex(Problem, "^too_large$"):
            await self.download()
        self.content_length = None
        self.body += b"x"
        with self.assertRaisesRegex(Problem, "^too_large$"):
            await self.download()

    async def test_telegram_size_refusal_is_recognized(self):
        self.enterContext(patch.object(api, "_post", telegram_post))
        for description, error in (
            ("Bad Request: file is too big", "too_large"), ("Bad Request: invalid file_id", "unavailable"),
        ):
            body = json.dumps({"ok": False, "description": description}).encode()

            async def chunks(_size):
                yield body

            @asynccontextmanager
            async def refuse(*args, **kwargs):
                yield NS(status=400, content=NS(iter_chunked=chunks))

            with patch.object(api, "_session", return_value=NS(post=refuse, get=self.get)):
                with self.assertRaisesRegex(Problem, f"^{error}$") as caught:
                    await self.download()
            self.assertIsNone(caught.exception.__context__)
        self.get.assert_not_called()

    async def test_timeout_and_failure_hide_request_details(self):
        self.body = RuntimeError(f"{TOKEN} {self.path} {OGG!r}")
        with self.assertNoLogs("custom_components.secretary"):
            with self.assertRaisesRegex(Problem, "^unavailable$") as caught:
                await self.download()
        self.assertIsNone(caught.exception.__context__)
        self.assertIsNone(caught.exception.__cause__)
        self.body = None
        with patch.object(api, "_DOWNLOAD_TIMEOUT", 0):
            with self.assertRaisesRegex(Problem, "^unavailable$") as caught:
                await self.download()
        self.assertIsNone(caught.exception.__context__)


class VoiceLimits(unittest.IsolatedAsyncioTestCase):
    async def test_off_and_oversized_notes_never_download(self):
        with patch.object(voice, "async_download_file") as download:
            for setting, note, error in (
                ("off", NOTE, "watch_voice_off"),
                ("automatic", api.Voice("sample", 601, None), "watch_voice_too_long"),
                ("automatic", api.Voice("sample", 1, api.FILE_BYTE_LIMIT + 1), "watch_voice_too_long"),
            ):
                with self.assertRaisesRegex(voice.VoiceError, f"^{error}$"):
                    await voice.async_transcribe(
                        NS(), TOKEN, note, setting=setting, language="en", authorize=AsyncMock(),
                    )
            download.assert_not_called()


@unittest.skipUnless(HAS_HA, "Requires Home Assistant speech-to-text")
class VoiceRecognition(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = NS(data={})
        self.authorize = AsyncMock()
        self.engine = SpeechEntity()
        self.engine.recognize = AsyncMock(return_value=stt.SpeechResult("Sample transcript", stt.SpeechResultState.SUCCESS))
        self.engines = {"stt.direct": self.engine}
        self.preferred = self.enterContext(patch.object(voice, "_preferred_engine", return_value="stt.direct"))
        self.default = self.enterContext(patch.object(stt, "async_default_engine", return_value=None))
        self.lookup = self.enterContext(patch.object(
            stt, "async_get_speech_to_text_engine", side_effect=lambda hass, eid: self.engines.get(eid),
        ))
        self.download = self.enterContext(patch.object(voice, "async_download_file", return_value=OGG))

    async def recognize(self, setting="automatic", language="en-GB"):
        return await voice.async_transcribe(
            self.hass, TOKEN, NOTE, setting=setting, language=language, authorize=self.authorize,
        )

    def legacy_engine(self):
        async def recognize(metadata, stream):
            self.assertEqual([chunk async for chunk in stream], [PCM])
            return stt.SpeechResult("Converted speech", stt.SpeechResultState.SUCCESS)

        engine = NS(
            supported_languages=["en-US"],
            check_metadata=lambda metadata: metadata.format == stt.AudioFormats.WAV,
            async_process_audio_stream=AsyncMock(side_effect=recognize),
        )
        self.engines["legacy"] = engine
        return engine

    async def test_direct_ogg_uses_preferred_entity_and_language(self):
        self.assertEqual(await self.recognize(language="ru"), "Sample transcript")
        metadata, chunks = self.engine.recognize.call_args.args
        self.assertEqual(chunks, [OGG])
        self.assertEqual(metadata, stt.SpeechMetadata(
            "ru-RU", stt.AudioFormats.OGG, stt.AudioCodecs.OPUS, stt.AudioBitRates.BITRATE_16,
            stt.AudioSampleRates.SAMPLERATE_48000, stt.AudioChannels.CHANNEL_MONO,
        ))
        self.default.assert_not_called()
        self.authorize.assert_awaited_once()

    async def test_explicit_engine_does_not_fall_back(self):
        for entity, language in (("stt.missing", "en"), ("stt.direct", "fi")):
            with self.assertRaisesRegex(voice.VoiceError, "^watch_voice_no_engine$"):
                await self.recognize(setting=entity, language=language)
        self.download.assert_not_awaited()
        self.preferred.assert_not_called()
        self.default.assert_not_called()

    async def test_pcm_conversion_and_fallback_to_legacy_default(self):
        engine = self.legacy_engine()
        self.engine._attr_available = False
        self.default.return_value = "legacy"
        with (
            patch.object(voice, "_ffmpeg_binary", return_value="synthetic-ffmpeg"),
            patch.object(voice, "_convert", return_value=PCM) as convert,
        ):
            self.assertEqual(await self.recognize(), "Converted speech")
        convert.assert_awaited_once_with("synthetic-ffmpeg", OGG, rate=16000, channels=1, bits=16)
        metadata, _ = engine.async_process_audio_stream.call_args.args
        self.assertEqual(metadata, stt.SpeechMetadata(
            "en-US", stt.AudioFormats.WAV, stt.AudioCodecs.PCM, stt.AudioBitRates.BITRATE_16,
            stt.AudioSampleRates.SAMPLERATE_16000, stt.AudioChannels.CHANNEL_MONO,
        ))
        self.assertEqual(self.authorize.await_count, 2)

    async def test_no_usable_engine_without_ffmpeg(self):
        self.legacy_engine()
        self.preferred.return_value = "legacy"
        with patch.object(voice, "_ffmpeg_binary", return_value=None):
            with self.assertRaisesRegex(voice.VoiceError, "^watch_voice_no_engine$"):
                await self.recognize()
        self.download.assert_not_awaited()

    async def test_missing_ffmpeg_binary_counts_as_no_converter(self):
        manager = NS(binary="/synthetic/missing/ffmpeg")
        with patch.dict(sys.modules, {
            "homeassistant.components.ffmpeg": NS(get_ffmpeg_manager=lambda _: manager),
        }):
            self.assertIsNone(voice._ffmpeg_binary(None))
            manager.binary = sys.executable
            self.assertEqual(voice._ffmpeg_binary(None), sys.executable)

    async def test_pcm_conversion_prefers_standard_metadata_then_uses_declared_options(self):
        engine = self.engine
        engine.supported_formats = [stt.AudioFormats.WAV]
        engine.supported_codecs = [stt.AudioCodecs.PCM]
        engine.supported_sample_rates = [
            stt.AudioSampleRates.SAMPLERATE_44100, stt.AudioSampleRates.SAMPLERATE_16000,
        ]
        engine.supported_channels = [stt.AudioChannels.CHANNEL_STEREO, stt.AudioChannels.CHANNEL_MONO]
        engine.supported_bit_rates = [stt.AudioBitRates.BITRATE_24, stt.AudioBitRates.BITRATE_16]
        for standard in (True, False):
            if not standard:
                engine.supported_sample_rates = engine.supported_sample_rates[:1]
                engine.supported_channels = engine.supported_channels[:1]
                engine.supported_bit_rates = engine.supported_bit_rates[:1]
            with self.subTest(standard=standard):
                with (
                    patch.object(voice, "_ffmpeg_binary", return_value="synthetic-ffmpeg"),
                    patch.object(voice, "_convert", return_value=PCM) as convert,
                ):
                    self.assertEqual(await self.recognize(), "Sample transcript")
                metadata, chunks = engine.recognize.call_args.args
                self.assertEqual(chunks, [PCM])
                self.assertEqual(metadata, stt.SpeechMetadata(
                    "en-GB", stt.AudioFormats.WAV, stt.AudioCodecs.PCM,
                    stt.AudioBitRates.BITRATE_16 if standard else stt.AudioBitRates.BITRATE_24,
                    stt.AudioSampleRates.SAMPLERATE_16000 if standard else stt.AudioSampleRates.SAMPLERATE_44100,
                    stt.AudioChannels.CHANNEL_MONO if standard else stt.AudioChannels.CHANNEL_STEREO,
                ))
                convert.assert_awaited_once_with(
                    "synthetic-ffmpeg", OGG,
                    rate=metadata.sample_rate.value, channels=metadata.channel.value, bits=metadata.bit_rate.value,
                )

    async def test_failure_blank_text_and_full_text_limit(self):
        for result, error in (
            (stt.SpeechResult(None, stt.SpeechResultState.ERROR), "watch_voice_unrecognized"),
            (stt.SpeechResult(" \n", stt.SpeechResultState.SUCCESS), "watch_voice_unrecognized"),
            (stt.SpeechResult("x" * 16001, stt.SpeechResultState.SUCCESS), "watch_voice_too_long"),
        ):
            self.engine.recognize.return_value = result
            with self.assertRaisesRegex(voice.VoiceError, f"^{error}$"):
                await self.recognize()
        text = "x" * 16000
        self.engine.recognize.return_value = stt.SpeechResult(text, stt.SpeechResultState.SUCCESS)
        self.assertEqual(await self.recognize(), text)

    async def test_provider_exceptions_and_timeouts_are_private(self):
        self.engine.recognize.side_effect = RuntimeError(f"{TOKEN} {OGG!r} Sample transcript")
        with self.assertNoLogs("custom_components.secretary"):
            with self.assertRaisesRegex(voice.VoiceError, "^watch_voice_unavailable$") as caught:
                await self.recognize()
        self.assertIsNone(caught.exception.__context__)
        async def blocked(*args):
            await asyncio.Event().wait()

        self.engine.recognize.side_effect = blocked
        with patch.object(voice, "_RECOGNITION_TIMEOUT", 0):
            with self.assertRaisesRegex(voice.VoiceError, "^watch_voice_unavailable$"):
                await self.recognize()


class VoiceConversion(unittest.IsolatedAsyncioTestCase):
    def process(self, audio, *, finished=True):
        reader = asyncio.StreamReader()
        reader.feed_data(audio)
        process = NS(stdout=reader, stdin=Mock(drain=AsyncMock()), returncode=0 if finished else None)
        if finished:
            reader.feed_eof()

        def kill():
            process.returncode = -9
            reader.feed_eof()

        process.kill = Mock(side_effect=kill)
        process.wait = AsyncMock(side_effect=lambda: process.returncode)
        return process

    async def test_ffmpeg_pipes_return_pcm_and_close(self):
        for rate, channels, bits, sample_format in ((16000, 1, 16, "s16le"), (44100, 2, 24, "s24le"), (8000, 1, 8, "u8")):
            with self.subTest(bits=bits):
                process = self.process(PCM)
                with patch.object(asyncio, "create_subprocess_exec", return_value=process) as spawn:
                    self.assertEqual(await voice._convert(
                        "synthetic-ffmpeg", OGG, rate=rate, channels=channels, bits=bits,
                    ), PCM)
                args, options = spawn.call_args
                self.assertEqual(args[0], "synthetic-ffmpeg")
                self.assertIn("-nostdin", args)
                self.assertEqual(args[-7:], (
                    "-ac", str(channels), "-ar", str(rate), "-f", sample_format, "pipe:1",
                ))
                self.assertEqual(options, {
                    "stdin": asyncio.subprocess.PIPE, "stdout": asyncio.subprocess.PIPE,
                    "stderr": asyncio.subprocess.DEVNULL,
                })
                process.stdin.write.assert_called_once_with(OGG)
                process.stdin.close.assert_called_once()
                process.wait.assert_awaited()
                process.kill.assert_not_called()

    async def test_excess_output_and_timeout_kill_and_reap(self):
        for data, timeout, error in ((b"1234567", 30, voice.VoiceError), (b"", 0, TimeoutError)):
            process = self.process(data, finished=False)
            with (
                patch.object(asyncio, "create_subprocess_exec", return_value=process),
                patch.object(voice, "_DURATION_LIMIT", 1),
                patch.object(voice, "_CONVERSION_TIMEOUT", timeout),
            ):
                with self.assertRaises(error):
                    await voice._convert("synthetic-ffmpeg", OGG, rate=1, channels=2, bits=24)
            process.kill.assert_called_once()
            process.wait.assert_awaited_once()
