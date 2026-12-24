"""
Sarvam speech-to-text over the newer "realtime" connection.

The problem this exists for: Amma answers her 9pm call with "ஓ அப்படியா" and
the agent writes down "போ அப்படின்னா". The words are wrong before the model
ever sees them.

The cause is not the Sarvam model. It is the old connection the LiveKit
plugin (livekit-plugins-sarvam 1.8.4) talks to, wss://api.sarvam.ai/
speech-to-text/ws, which Sarvam now lists as "Legacy". Measured on 26 Nov 2026
with the same clips sent to both (scratchpad stt_ab/compare.py):

  1. It keeps too little audio from before it decides speech started, so a
     short first sound is cut off. "ஓ அப்படியா" came back as "அப்படியா".
  2. It ends a sentence after somewhere between 0.4 s and 0.9 s of silence:
     a 0.4 s breath stays together, a 0.88 s pause splits "ஓகே… அர்ஷு" into
     two pieces that are each guessed at alone. (This one is minor; the
     realtime connection does the same at 500-600 ms of silence.)
  3. On phone audio, where the deep part of the voice (below 300 Hz) is
     missing, its speech detector never fires and nothing is transcribed. No
     setting on the old connection fixed this.

The realtime connection (wss://api.sarvam.ai/speech-to-text-realtime/ws)
keeps 300 ms before speech by default, heard every phone clip, and accepts
key words ("arshu", "Kumar") that a general Tamil model would otherwise spell
as a common word.

Speed: Sarvam's default is to wait 1 s of silence before ending a sentence,
which returned the words 1.45 s after speech ended (median, 5 clips) against
0.79 s on the old connection. At 600 ms it was 1.03 s and a 0.4 s breath
still stayed in one piece; at 500 ms, 0.87 s. get_stt_plugin uses 600 ms
(SARVAM_STT_SILENCE_MS) because the person on a reminder call may be elderly
and pause mid-sentence.

The LiveKit plugin does not know this connection, so this file is the plugin:
it takes audio from the call, sends it to Sarvam in 100 ms pieces, and turns
what comes back into the events LiveKit's agent session listens for.

Wire format: https://docs.sarvam.ai/api-reference/speech-to-text/transcribe/realtime/ws
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import urllib.parse
import wave
import weakref

import aiohttp
from livekit import rtc
from livekit.agents import (
    APIConnectionError,
    APIConnectOptions,
    APIStatusError,
    stt,
    utils,
)
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS, NOT_GIVEN, NotGivenOr
from livekit.agents.utils import AudioBuffer

logger = logging.getLogger("sarvam-realtime-stt")
# Same as the reminder worker's own logger: the debug lines below must show
# even when the root logger is quieter.
logger.setLevel(logging.INFO)

REALTIME_URL = "wss://api.sarvam.ai/speech-to-text-realtime/ws"
SAMPLE_RATE = 16000
# Sarvam recommends ~100 ms per message. 16 kHz x 2 bytes x 0.1 s.
_CHUNK_BYTES = SAMPLE_RATE * 2 // 10
# How long to wait for the final words after Sarvam says "speech ended" before
# telling LiveKit the turn is over anyway. LiveKit wants the words first, then
# the end; a turn that ends with no words would make the agent answer silence.
_FINAL_GRACE_SECONDS = 1.0

# Errors that will not get better by reconnecting: a bad key, a bad setting.
_FATAL_CODES = {"invalid_subscription_key", "invalid_request", "invalid_model"}


class SarvamRealtimeSTT(stt.STT):
    """Streaming Sarvam STT on the realtime WebSocket. Streaming only."""

    def __init__(
        self,
        *,
        language: str = "ta-IN",
        model: str = "saaras:v4",
        mode: str = "transcribe",
        keyterms: list[str] | None = None,
        prompt: str | None = None,
        threshold: float | None = None,
        silence_duration_ms: int | None = None,
        prefix_padding_ms: int | None = None,
        min_speech_duration_ms: int | None = None,
        api_key: str | None = None,
        http_session: aiohttp.ClientSession | None = None,
    ) -> None:
        super().__init__(
            capabilities=stt.STTCapabilities(
                streaming=True,
                interim_results=True,
                offline_recognize=False,
                keyterms=True,
            )
        )
        self._api_key = api_key or os.environ.get("SARVAM_API_KEY")
        if not self._api_key:
            raise ValueError("SARVAM_API_KEY is not set")
        self._language = language
        self._model = model
        self._mode = mode
        # Sarvam allows 50 key words of up to 64 characters. Blank ones and
        # duplicates are dropped rather than sent, so a missing person name
        # does not become an empty key word.
        seen: set[str] = set()
        self._keyterms = []
        for term in keyterms or []:
            term = (term or "").strip()[:64]
            if term and term.lower() not in seen:
                seen.add(term.lower())
                self._keyterms.append(term)
        self._keyterms = self._keyterms[:50]
        self._prompt = prompt
        self._vad = {
            "threshold": threshold,
            "silence_duration_ms": silence_duration_ms,
            "prefix_padding_ms": prefix_padding_ms,
            "min_speech_duration_ms": min_speech_duration_ms,
        }
        self._session = http_session
        self._streams: weakref.WeakSet[SarvamRealtimeStream] = weakref.WeakSet()

    @property
    def model(self) -> str:
        return self._model

    @property
    def provider(self) -> str:
        return "Sarvam"

    def url(self) -> str:
        params = {
            "language_code": self._language,
            "model": self._model,
            "mode": self._mode,
            "encoding": "linear16",
            "sample_rate": str(SAMPLE_RATE),
        }
        for key, value in self._vad.items():
            if value is not None:
                params[key] = str(value)
        if self._keyterms:
            params["keyterms"] = json.dumps(self._keyterms, ensure_ascii=False)
        if self._prompt:
            params["prompt"] = self._prompt
        return f"{REALTIME_URL}?{urllib.parse.urlencode(params)}"

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = utils.http_context.http_session()
        return self._session

    async def _recognize_impl(
        self,
        buffer: AudioBuffer,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions,
    ) -> stt.SpeechEvent:
        raise NotImplementedError("SarvamRealtimeSTT is streaming only")

    def stream(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> SarvamRealtimeStream:
        s = SarvamRealtimeStream(stt=self, conn_options=conn_options)
        self._streams.add(s)
        return s


class SarvamRealtimeStream(stt.RecognizeStream):
    def __init__(self, *, stt: SarvamRealtimeSTT, conn_options: APIConnectOptions) -> None:
        # sample_rate makes LiveKit resample the call audio (48 kHz from a
        # browser, 8 kHz from a phone bridge) to 16 kHz before it reaches us.
        super().__init__(stt=stt, conn_options=conn_options, sample_rate=SAMPLE_RATE)
        self._owner = stt
        self._request_id = ""
        self._speaking = False
        self._final_seen = False   # did this utterance's words arrive yet?
        self._end_pending = False  # did Sarvam say "speech ended" yet?
        self._grace_task: asyncio.Task | None = None
        self._debug_wav: wave.Wave_write | None = None

    def _open_debug_wav(self) -> None:
        """
        Save exactly the audio sent to Sarvam, when SARVAM_STT_DEBUG_DIR is set.

        The problem: Sarvam's own website hears a sentence correctly and the
        test call does not. Reading code cannot say whether the audio arriving
        at Sarvam sounds clean. This file can be listened to, and uploaded to
        Sarvam's website: if the website gets it right from this file, the
        audio is fine and the difference is a setting; if it gets it wrong,
        the audio was damaged on the way.

        Off unless the variable is set. One file per connection to Sarvam.
        """
        debug_dir = os.environ.get("SARVAM_STT_DEBUG_DIR", "").strip()
        if not debug_dir:
            return
        os.makedirs(debug_dir, exist_ok=True)
        path = os.path.abspath(
            os.path.join(debug_dir, f"sarvam-{time.strftime('%Y%m%d-%H%M%S')}-{id(self):x}.wav")
        )
        wav = wave.open(path, "wb")
        wav.setnchannels(1)
        wav.setsampwidth(2)  # linear16: two bytes per sample
        wav.setframerate(SAMPLE_RATE)
        self._debug_wav = wav
        logger.info(f"STT debug: saving the audio Sarvam hears to {path}")

    def _close_debug_wav(self) -> None:
        if self._debug_wav is not None:
            try:
                self._debug_wav.close()
            finally:
                self._debug_wav = None

    async def _run(self) -> None:
        session = self._owner._ensure_session()
        try:
            ws = await asyncio.wait_for(
                session.ws_connect(
                    self._owner.url(), headers={"api-subscription-key": self._owner._api_key}
                ),
                self._conn_options.timeout,
            )
        except aiohttp.WSServerHandshakeError as e:
            raise APIStatusError(
                f"Sarvam realtime STT refused the connection ({e.status})",
                status_code=e.status,
                retryable=e.status not in (401, 403),
            ) from e
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise APIConnectionError("could not connect to Sarvam realtime STT") from e

        input_done = asyncio.Event()
        self._open_debug_wav()

        async def send() -> None:
            pending = bytearray()
            async for item in self._input_ch:
                if isinstance(item, rtc.AudioFrame):
                    pending.extend(item.data.tobytes())
                    while len(pending) >= _CHUNK_BYTES:
                        await self._send_audio(ws, bytes(pending[:_CHUNK_BYTES]))
                        del pending[:_CHUNK_BYTES]
                # A flush from LiveKit needs nothing more: Sarvam decides
                # where sentences end itself (endpointing=vad). Its own
                # "flush" message is only allowed in manual mode.
            if pending:
                await self._send_audio(ws, bytes(pending))
            input_done.set()
            # "end" makes Sarvam finish the last sentence and then close.
            await ws.send_str(json.dumps({"event": "end"}))

        async def recv() -> None:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    self._handle(data)
                    # Sarvam says the session is over but leaves the socket
                    # open; waiting for it to close would hang the stream.
                    if data.get("event") == "session.end":
                        break
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.CLOSING):
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    raise APIConnectionError(f"Sarvam realtime STT socket error: {ws.exception()}")
            # Closed by Sarvam while the call is still sending audio: reconnect.
            if not input_done.is_set():
                raise APIConnectionError(
                    f"Sarvam realtime STT closed the connection (code {ws.close_code})",
                    retryable=ws.close_code not in (1003, 4000),
                )

        tasks = [asyncio.create_task(send()), asyncio.create_task(recv())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for t in done:
                t.result()  # surface the first error, if any
            await asyncio.gather(*tasks)
        finally:
            await utils.aio.gracefully_cancel(*tasks)
            if self._grace_task:
                self._grace_task.cancel()
            self._close_debug_wav()
            await ws.close()

    async def _send_audio(self, ws: aiohttp.ClientWebSocketResponse, pcm: bytes) -> None:
        if self._debug_wav is not None:
            self._debug_wav.writeframes(pcm)
        await ws.send_str(
            json.dumps({"event": "audio_input", "audio": base64.b64encode(pcm).decode()})
        )

    # ---- what Sarvam sends back ----------------------------------------

    def _handle(self, m: dict) -> None:
        ev = m.get("event")
        if ev == "session.begin":
            self._request_id = m.get("request_id", "")
            logger.debug("Sarvam realtime session began", extra={"config": m.get("config")})
        elif ev == "vad.speech_start":
            self._on_speech_start()
        elif ev == "transcript.partial":
            text = (m.get("text") or "").strip()
            if text:
                if not self._speaking:
                    self._on_speech_start()
                self._send(stt.SpeechEventType.INTERIM_TRANSCRIPT, text)
        elif ev == "transcript.final":
            self._on_final((m.get("text") or "").strip())
        elif ev == "vad.speech_end":
            self._on_speech_end()
        elif ev == "session.end":
            seconds = float(m.get("audio_duration_s") or 0.0)
            if seconds:
                self._event_ch.send_nowait(
                    stt.SpeechEvent(
                        type=stt.SpeechEventType.RECOGNITION_USAGE,
                        request_id=self._request_id,
                        recognition_usage=stt.RecognitionUsage(audio_duration=seconds),
                    )
                )
        elif ev == "error":
            code = m.get("code") or ""
            text = f"Sarvam realtime STT error {code}: {m.get('message')}"
            if m.get("is_fatal"):
                raise APIStatusError(
                    text,
                    status_code=int(m.get("status_code") or 500),
                    retryable=code not in _FATAL_CODES,
                )
            logger.warning(text)

    def _on_speech_start(self) -> None:
        # A new sentence began while the last one was still waiting for its
        # words: close the last one now. Its words, if they come, are still
        # passed on as a final transcript.
        if self._speaking and self._end_pending:
            self._emit_end()
        if self._speaking:
            return
        self._speaking = True
        self._final_seen = False
        self._end_pending = False
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=stt.SpeechEventType.START_OF_SPEECH,
                request_id=self._request_id,
                speech_start_time=time.time(),
            )
        )

    def _on_final(self, text: str) -> None:
        # Words that arrive after the turn was already closed (the grace ran
        # out) are still sent. LiveKit accepts a late final and adds it to the
        # conversation; opening a new "speech started" for it would leave a
        # turn that never ends.
        if text:
            if self._debug_wav is not None:
                logger.info(f"STT debug: Sarvam final words: {text}")
            self._send(stt.SpeechEventType.FINAL_TRANSCRIPT, text)
        self._final_seen = True
        if self._end_pending:
            self._emit_end()

    def _on_speech_end(self) -> None:
        if not self._speaking:
            return
        self._end_pending = True
        if self._final_seen:
            self._emit_end()
        elif self._grace_task is None:
            self._grace_task = asyncio.create_task(self._end_after_grace())

    async def _end_after_grace(self) -> None:
        await asyncio.sleep(_FINAL_GRACE_SECONDS)
        self._grace_task = None
        if self._speaking and self._end_pending:
            self._emit_end()

    def _emit_end(self) -> None:
        if not self._speaking:
            return
        self._speaking = False
        self._end_pending = False
        if self._grace_task:
            self._grace_task.cancel()
            self._grace_task = None
        self._event_ch.send_nowait(
            stt.SpeechEvent(type=stt.SpeechEventType.END_OF_SPEECH, request_id=self._request_id)
        )

    def _send(self, kind: stt.SpeechEventType, text: str) -> None:
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=kind,
                request_id=self._request_id,
                alternatives=[stt.SpeechData(language=self._owner._language, text=text)],
            )
        )
