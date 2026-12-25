"""Recognize Telegram voice notes using Home Assistant's speech engine."""

import asyncio
from contextlib import suppress
from dataclasses import replace
from itertools import product
import shutil

from .planner import Problem
from .telegram_bot_api import FILE_BYTE_LIMIT, Voice, async_download_file

_DURATION_LIMIT = 600
_TEXT_LIMIT = 16000
_CHUNK_SIZE = 65536
_CONVERSION_TIMEOUT = 30
_RECOGNITION_TIMEOUT = 120


class VoiceError(Problem):
    """A localized failure with no provider or message details."""


def _preferred_engine(hass):
    try:
        from homeassistant.components.assist_pipeline import PipelineNotFound, async_get_pipeline
    except ImportError:
        return None
    try:
        return async_get_pipeline(hass).stt_engine
    except (KeyError, PipelineNotFound):
        return None


def _ffmpeg_binary(hass):
    try:
        from homeassistant.components.ffmpeg import get_ffmpeg_manager

        return shutil.which(get_ffmpeg_manager(hass).binary)
    except (ImportError, ValueError):
        return None


def _pcm_metadata(engine, preferred):
    if engine.check_metadata(preferred):
        return preferred
    for rate, channel, bits in product(
        engine.supported_sample_rates, engine.supported_channels, engine.supported_bit_rates,
    ):
        metadata = replace(preferred, sample_rate=rate, channel=channel, bit_rate=bits)
        if engine.check_metadata(metadata):
            return metadata
    return None


def _speech_engine(hass, setting, language):
    from homeassistant.components import stt
    from homeassistant.util.language import matches

    def usable(engine_id):
        if not engine_id:
            return None
        engine = stt.async_get_speech_to_text_engine(hass, engine_id)
        if engine is None or not getattr(engine, "available", True):
            return None
        languages = matches(language, engine.supported_languages)
        if not languages:
            return None
        ogg = stt.SpeechMetadata(
            language=languages[0], format=stt.AudioFormats.OGG, codec=stt.AudioCodecs.OPUS,
            bit_rate=stt.AudioBitRates.BITRATE_16, sample_rate=stt.AudioSampleRates.SAMPLERATE_48000,
            channel=stt.AudioChannels.CHANNEL_MONO,
        )
        if engine.check_metadata(ogg):
            return engine, ogg, None
        preferred_pcm = replace(
            ogg, format=stt.AudioFormats.WAV, codec=stt.AudioCodecs.PCM,
            sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
        )
        if (pcm := _pcm_metadata(engine, preferred_pcm)) and (binary := _ffmpeg_binary(hass)):
            return engine, pcm, binary
        return None

    if setting == "automatic":
        return usable(_preferred_engine(hass)) or usable(stt.async_default_engine(hass))
    return usable(setting)


async def _chunks(audio):
    for offset in range(0, len(audio), _CHUNK_SIZE):
        yield audio[offset:offset + _CHUNK_SIZE]


async def _write_audio(pipe, audio):
    try:
        async for chunk in _chunks(audio):
            pipe.write(chunk)
            await pipe.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        pipe.close()


async def _convert(binary, audio, *, rate, channels, bits):
    """Stream raw PCM as Assist does for engines that declare WAV/PCM input."""
    sample_format = "u8" if bits == 8 else f"s{bits}le"
    byte_limit = _DURATION_LIMIT * rate * channels * (bits // 8)
    async with asyncio.timeout(_CONVERSION_TIMEOUT):
        process = await asyncio.create_subprocess_exec(
            binary, "-nostdin", "-protocol_whitelist", "pipe", "-f", "ogg", "-i", "pipe:0",
            "-map", "0:a:0", "-ac", str(channels), "-ar", str(rate), "-f", sample_format, "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        writer = asyncio.create_task(_write_audio(process.stdin, audio))
        try:
            try:
                await process.stdout.readexactly(byte_limit + 1)
            except asyncio.IncompleteReadError as err:
                pcm = err.partial
            else:
                raise VoiceError("watch_voice_too_long")
            await writer
            if await process.wait() != 0 or not pcm:
                raise VoiceError("watch_voice_unrecognized")
            return pcm
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            writer.cancel()
            # A paused stdout pipe can keep wait() pending after the process dies.
            while await process.stdout.read(_CHUNK_SIZE):
                pass
            await process.wait()
            await asyncio.gather(writer, return_exceptions=True)


async def async_transcribe(hass, token, voice: Voice, *, setting, language, authorize):
    """Check access between the download and provider calls and return the full text."""
    if setting == "off":
        raise VoiceError("watch_voice_off")
    if voice.duration > _DURATION_LIMIT or (voice.file_size is not None and voice.file_size > FILE_BYTE_LIMIT):
        raise VoiceError("watch_voice_too_long")

    error = "watch_voice_unavailable"
    try:
        try:
            from homeassistant.components.stt import SpeechResultState, SpeechToTextEntity

            selected = _speech_engine(hass, setting, language)
        except (ImportError, KeyError):
            selected = None
        if selected is None:
            raise VoiceError("watch_voice_no_engine")
        engine, metadata, binary = selected
        audio = await async_download_file(hass, token, voice.file_id)
        await authorize()
        if binary:
            try:
                audio = await _convert(
                    binary, audio, rate=metadata.sample_rate.value, channels=metadata.channel.value,
                    bits=metadata.bit_rate.value,
                )
            except FileNotFoundError:
                raise VoiceError("watch_voice_no_engine")
            await authorize()
        if isinstance(engine, SpeechToTextEntity):
            process = engine.internal_async_process_audio_stream
        else:
            process = engine.async_process_audio_stream
        async with asyncio.timeout(_RECOGNITION_TIMEOUT):
            result = await process(metadata, _chunks(audio))
        if result.result != SpeechResultState.SUCCESS or not isinstance(result.text, str) or not result.text.strip():
            raise VoiceError("watch_voice_unrecognized")
        if len(result.text) > _TEXT_LIMIT:
            raise VoiceError("watch_voice_too_long")
        return result.text
    except VoiceError as err:
        error = str(err)
    except Problem as err:
        if str(err) == "too_large":
            error = "watch_voice_too_long"
    except Exception:
        pass
    # Provider exceptions can contain audio, transcripts or request URLs.
    raise VoiceError(error)
