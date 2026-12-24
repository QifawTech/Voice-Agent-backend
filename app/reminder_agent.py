"""
Voice Agent Platform — Reminder Call Agent (phase 3)

The problem: an engine that can dial a telephone is not yet a reminder. Someone
has to pick up, be told the thing in their own language, say that they have
done it, and have that answer recorded — otherwise the call is a robocall and
the green tick in Chennai is a lie.

This is the worker that does the talking. The voice channel
(`app/services/channels/voice.py`) rings the phone and puts this agent in the
room; everything after "hello" happens here, and it ends with one of three
outcomes written to the database: done, snoozed, or nobody really answered.

Why this is a separate worker from `livekit_agent.py`
-----------------------------------------------------
That worker answers the phone for restaurants, and it accepts any room it is
offered. Running the reminder calls through it would mean one prompt bug could
have a restaurant agent phoning somebody's mother, or a reminder agent taking
a dinner order. So this worker registers under its own explicit dispatch name
(`CALL_AGENT_NAME`, default "nudge-reminder") and LiveKit only ever hands it
rooms that asked for it by name.

What it deliberately shares with the restaurant worker: the STT and TTS plugin
selection. Those encode a year of hard-won detail about which engine handles
which language — English on Deepgram because Sarvam never finalises, the
ElevenLabs provider-first branch, the pace clamp. Copying that would have
produced a second copy to keep in sync, which is the mistake this codebase has
already made once with its prompt builders.

Run it:

    python -m app.reminder_agent dev      # local
    python -m app.reminder_agent start    # production
"""

import asyncio
import json
import logging
import os
import time
import uuid

from dotenv import load_dotenv
from livekit.agents import (
    AutoSubscribe,
    JobContext,
    JobProcess,
    RunContext,
    WorkerOptions,
    cli,
    function_tool,
)
from livekit.agents.voice import AgentSession
from livekit.plugins import openai, silero

from app.config import get_settings
from app.services.call_style import CallStyle, read_call_style
from app.services.message_builder import SpokenScript
from app.services.reminder_prompts import build_call_instructions

# Reused rather than reimplemented. See the module docstring.
from app.livekit_agent import FilteredAgent, get_stt_plugin, get_tts_plugin

load_dotenv()

logger = logging.getLogger("nudge-reminder-agent")
logger.setLevel(logging.INFO)


# How long to wait for the person to say anything at all after the reminder has
# been spoken. A voicemail greeting runs for ten to twenty seconds and then
# beeps; a human answers within two or three. Twelve seconds is long enough for
# an elderly person to find their words and short enough that the ladder still
# has time to try WhatsApp inside the grace window.
SILENCE_TIMEOUT_SECONDS = float(os.environ.get("CALL_SILENCE_TIMEOUT", "12"))

# How long to wait, after the person has stopped talking and the reminder is
# closed, before hanging up. Enough for the confirmation sentence to finish
# playing — cutting the line mid-"thank you" sounds like a dropped call.
HANGUP_GRACE_SECONDS = 3.0


def prewarm(proc: JobProcess) -> None:
    """
    Load the voice-activity model once per worker process.

    Loading it per call would add a second of silence to the start of every
    reminder — and the start of the call is exactly where silence loses the
    listener.
    """
    proc.userdata["vad"] = silero.VAD.load()
    logger.info("VAD model prewarmed")


def _script_from_metadata(metadata: dict) -> SpokenScript:
    """
    Rebuild the script the engine composed.

    The wording is composed before the call is placed and passed in, not
    decided here. The opening sentence is the one an 82-year-old hears from an
    unknown number at 21:00, so it is written by `message_builder.py`, reviewed
    in one place, and spoken verbatim — never generated on the call.
    """
    return SpokenScript(
        language=metadata.get("language") or "english",
        opening=metadata.get("opening") or "",
        facts=metadata.get("facts") or "",
        confirm_done=metadata.get("confirm_done") or "",
        confirm_snooze=metadata.get("confirm_snooze") or "",
    )


class CallOutcome:
    """
    What this call turned out to be. Mutated by the tools, read at shutdown.

    A plain object rather than a return value because the tools are called by
    the model mid-conversation and the recording happens when the room closes,
    which may be several seconds and a goodbye later.
    """

    def __init__(self) -> None:
        self.answer: str | None = None      # "done" | "snoozed" | "refused"
        self.human_spoke: bool = False
        self.turns: int = 0


class ReminderAgent(FilteredAgent):
    """
    The agent on a reminder call.

    Three tools, and no others. A reminder call that can do a fourth thing is
    a reminder call that will eventually do the fourth thing by mistake.
    """

    def __init__(
        self,
        *,
        script: SpokenScript,
        occurrence_id: uuid.UUID,
        person_name: str,
        outcome: CallOutcome,
        engine_factory,
        tts_provider: str,
        style: CallStyle | None = None,
        test: bool = False,
    ) -> None:
        super().__init__(
            language=script.language,
            tts_provider=tts_provider,
            instructions=build_call_instructions(script, style),
        )
        self._script = script
        self._occurrence_id = occurrence_id
        self._person_name = person_name
        self._outcome = outcome
        self._engine_factory = engine_factory
        # A test call from the dashboard. The owner is hearing what Amma would
        # hear, so the conversation runs exactly the same, but nothing is
        # written: a test "yes, I took it" must never tick a real reminder.
        self._test = test

    @function_tool()
    async def mark_done(self, context: RunContext) -> str:
        """
        Record that the person has done the thing this call reminded them of.

        Call this only when they have clearly said so. Never on a guess.
        """
        if self._test:
            self._outcome.answer = "done"
            logger.info(f"TEST CALL done (not recorded) person={self._person_name}")
            return "Recorded as done."
        engine = self._engine_factory()
        changed = await engine.mark_done(self._occurrence_id, channel="call")
        self._outcome.answer = "done"
        logger.info(
            f"REMINDER done occurrence={self._occurrence_id} "
            f"person={self._person_name} changed={changed}"
        )
        # The model is told what to say next by the prompt; this string only
        # tells it the tool worked. Returning the sentence itself would invite
        # it to paraphrase the one sentence that must not be paraphrased.
        if changed:
            return "Recorded as done."
        return (
            "It was already closed — somebody answered this reminder another "
            "way. Say the confirmation anyway and end the call."
        )

    @function_tool()
    async def snooze(self, context: RunContext) -> str:
        """
        Put this reminder off for an hour, at the person's request.

        Call this when they say they are busy, will do it later, or ask to be
        reminded again.
        """
        if self._test:
            self._outcome.answer = "snoozed"
            logger.info(f"TEST CALL snoozed (not recorded) person={self._person_name}")
            return "Put off for an hour."
        engine = self._engine_factory()
        until = await engine.snooze(self._occurrence_id, channel="call")
        self._outcome.answer = "snoozed"
        logger.info(
            f"REMINDER snoozed occurrence={self._occurrence_id} "
            f"person={self._person_name} until={until}"
        )
        if until is None:
            return (
                "It could not be put off because it is already closed. Say the "
                "confirmation anyway and end the call."
            )
        return "Put off for an hour."

    @function_tool()
    async def record_refusal(self, context: RunContext) -> str:
        """
        Record that the person does not want these calls.

        Call this when they ask to stop being called. Do not argue with them.
        """
        self._outcome.answer = "refused"
        # Deliberately not writing `people.opted_out_at` from inside a phone
        # call. An opt-out stops every reminder for this person, medicine
        # included, and a mis-heard sentence must not be able to do that. It is
        # logged loudly for whoever set the reminder up to action.
        logger.warning(
            f"REMINDER refusal occurrence={self._occurrence_id} "
            f"person={self._person_name} — asked not to be called again"
        )
        return (
            "Noted. Tell them it will be passed on to the person who set this "
            "up, then end the call."
        )


async def entrypoint(ctx: JobContext) -> None:
    """
    One reminder call, start to finish.

    1. connect to the room the voice channel created
    2. read the script the engine composed
    3. wait for the phone to be answered
    4. say the reminder, verbatim
    5. listen; mark done or snooze if the person says so
    6. hang up, and record what the call actually was
    """
    started = time.perf_counter()
    await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)

    # ---- The script, from the dispatch metadata ----
    metadata: dict = {}
    if ctx.job.metadata:
        try:
            metadata = json.loads(ctx.job.metadata)
        except Exception as exc:
            logger.error(f"Could not parse job metadata: {exc}")

    if metadata.get("kind") != "reminder_call":
        # Defensive, and worth the four lines: this worker is dispatched by
        # name, so a room arriving here without a reminder in it means
        # something upstream is confused. Talking to whoever is on that line
        # would be worse than saying nothing.
        logger.error(
            f"Room {ctx.room.name} is not a reminder call "
            f"(kind={metadata.get('kind')!r}) — leaving without speaking"
        )
        return

    script = _script_from_metadata(metadata)
    person_name = metadata.get("person_name") or "there"
    voice_config = metadata.get("voice_config") or {}
    # Set only by the dashboard's test call (routes/agent_tests.py), never by
    # the engine. See ReminderAgent: the call is real, the record is not.
    is_test = metadata.get("test") is True

    # Parsed to a real UUID here rather than passed through as a string. The
    # occurrence id is what mark_done writes against, and a string that looks
    # like a UUID but is not one would fail at the end of the call — after the
    # person has already said they took their tablet.
    try:
        occurrence_id = uuid.UUID(str(metadata.get("occurrence_id")))
    except (TypeError, ValueError):
        logger.error(
            f"Reminder call {ctx.room.name} has no usable occurrence id "
            f"({metadata.get('occurrence_id')!r}) — leaving without speaking"
        )
        return

    if not script.opening:
        logger.error(
            f"Reminder call {ctx.room.name} has no opening line — "
            f"leaving without speaking"
        )
        return

    settings = get_settings()
    outcome = CallOutcome()

    # ---- A database engine bound to THIS job's event loop ----
    # The worker runs each job on its own loop, and a connection pooled on a
    # different loop fails in a way that looks like a hung call. Same pattern,
    # and the same reason, as resolve_tenant_from_metadata in livekit_agent.py.
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.database import create_engine as create_db_engine
    from app.services.reminder_engine import ReminderEngine

    db_engine = create_db_engine()
    session_factory = async_sessionmaker(db_engine, expire_on_commit=False)

    def engine_factory() -> "ReminderEngine":
        # A fresh ReminderEngine per tool call, sharing the one session
        # factory. Cheap: it holds no connections of its own.
        return ReminderEngine(session_factory=session_factory)

    # ---- Voice ----
    # The account's own choices, falling back to the platform defaults. A
    # reminder voice and a restaurant voice are separate decisions, which is
    # why voice_config lives per agent.
    tts_provider = str(voice_config.get("tts_provider") or "deepgram").lower()
    voice_gender = (
        "male" if str(voice_config.get("voice_gender", "female")).lower() == "male"
        else "female"
    )
    # The dashboard saves an agent's voice in the same shape as a restaurant's:
    # one voice per language under `voices`, or an ElevenLabs voice id and
    # model. One agent can ring Amma in Tamil and someone else in English, and
    # a Sarvam Tamil speaker is not a valid English voice, so the voice is
    # looked up for this call's language. The flat `voice` / `tts_model` keys
    # are the older shape, still read so nothing saved earlier stops working.
    if tts_provider == "elevenlabs":
        voice = voice_config.get("elevenlabs_voice_id") or voice_config.get("voice") or None
        tts_model = voice_config.get("elevenlabs_model") or voice_config.get("tts_model") or None
    else:
        voices = voice_config.get("voices") or {}
        voice = voices.get(script.language) or voice_config.get("voice") or None
        tts_model = voice_config.get("tts_model") or None
    try:
        pace = float(voice_config.get("pace") or 1.0)
    except (TypeError, ValueError):
        pace = 1.0
    # Slower than the restaurant default on purpose: the listener may be
    # elderly, may be hard of hearing, and has one chance to understand the
    # sentence. Clamped to what the TTS models accept.
    pace = max(0.5, min(2.0, pace))

    # Words the person may say back that a general Tamil model would spell as
    # something else: their own name, and on a payment call the business's
    # ("arshu" came back as அரசு and பரசு on phone audio without this).
    stt_plugin = get_stt_plugin(
        script.language,
        keyterms=[person_name if person_name != "there" else "", metadata.get("business_name") or ""],
    )
    tts_plugin = get_tts_plugin(
        script.language,
        tts_provider=tts_provider,
        voice_gender=voice_gender,
        voice=voice,
        pace=pace,
        model=tts_model,
    )

    extra_body = {}
    if os.environ.get("LLM_REASONING", "off").lower() != "on":
        extra_body["reasoning"] = {"enabled": False}

    llm = openai.LLM(
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
        api_key=os.environ.get("DEEPSEEK_API_KEY", ""),
        model=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
        extra_body=extra_body,
    )

    agent = ReminderAgent(
        script=script,
        occurrence_id=occurrence_id,
        person_name=person_name,
        outcome=outcome,
        engine_factory=engine_factory,
        tts_provider=tts_provider,
        # Tone, "who is calling" and extra facts, as the owner set them on the
        # agent. The opening sentence is not read here: it was already put
        # into script.opening by build_spoken, before the call was placed.
        style=read_call_style(voice_config),
        test=is_test,
    )

    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=stt_plugin,
        llm=llm,
        tts=tts_plugin,
        turn_handling={
            "endpointing": {
                # Longer than the restaurant agent's 0.4s. An elderly person
                # pauses mid-sentence, and an agent that talks over "I have…
                # taken it" has to ask again — which is the thing most likely
                # to lose the call.
                "min_delay": float(os.environ.get("CALL_ENDPOINTING_MIN_DELAY", "0.8")),
                "max_delay": float(os.environ.get("CALL_ENDPOINTING_MAX_DELAY", "3.0")),
            },
            "preemptive_generation": {"enabled": True, "preemptive_tts": True},
        },
    )

    # ---- Did anyone actually speak? ----
    # The one fact the delivery log cannot get from the carrier. A voicemail
    # answers the call, so "answered" alone is not evidence of a person.
    spoke = asyncio.Event()

    @session.on("user_input_transcribed")
    def _on_user_speech(ev) -> None:
        if ev.is_final and (ev.transcript or "").strip():
            outcome.human_spoke = True
            outcome.turns += 1
            spoke.set()
            logger.info(f"TRANSCRIPT person: {ev.transcript}")

    @session.on("conversation_item_added")
    def _on_agent_turn(ev) -> None:
        if getattr(ev.item, "role", None) == "assistant":
            logger.info(f"TRANSCRIPT agent : {ev.item.text_content}")

    # ---- Wait for the phone to be picked up ----
    # The channel dialled with wait_until_answered, so by the time this worker
    # has a room the call is answered — but the participant still has to arrive
    # in it, and speaking into an empty room says the reminder to nobody.
    try:
        await asyncio.wait_for(
            ctx.wait_for_participant(), timeout=settings.CALL_RINGING_TIMEOUT_SECONDS
        )
    # RuntimeError is LiveKit's "room disconnected while waiting": the line
    # went dead before anyone arrived (a phone hung up mid-ring, a test tab
    # closed). Same outcome as nobody joining, and left unhandled it took
    # the job down with a traceback instead of recording a missed call.
    except (asyncio.TimeoutError, RuntimeError):
        logger.warning(
            f"Nobody joined room {ctx.room.name} within "
            f"{settings.CALL_RINGING_TIMEOUT_SECONDS}s — nothing was said"
        )
        if not is_test:
            await _record(session_factory, occurrence_id, metadata, outcome, started, answered=False)
        await db_engine.dispose()
        return

    await session.start(agent=agent, room=ctx.room)

    # ---- Say the reminder, word for word ----
    # `say`, not `generate_reply`: the opening sentence is composed, reviewed
    # and translated in message_builder.py, and the model's job starts after it.
    # Letting the model open the call means the first thing Amma hears is
    # whatever it felt like saying tonight.
    await session.say(script.opening, allow_interruptions=True)
    logger.info(f"TRANSCRIPT agent : {script.opening}")

    # ---- Listen ----
    try:
        await asyncio.wait_for(spoke.wait(), timeout=SILENCE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        # Silence after the reminder. Almost always voicemail, sometimes a
        # handset picked up and put down on a table. Say it once more and go:
        # repeating forever into an answering machine spends money and teaches
        # the carrier that this number makes robocalls.
        logger.warning(
            f"No speech within {SILENCE_TIMEOUT_SECONDS}s in room "
            f"{ctx.room.name} — repeating once and hanging up"
        )
        await session.say(script.opening, allow_interruptions=False)
        await asyncio.sleep(HANGUP_GRACE_SECONDS)
    else:
        # Somebody is there. Let the conversation run until the model has an
        # answer and the room closes, bounded by the hard ceiling LiveKit is
        # already enforcing via max_call_duration.
        deadline = time.perf_counter() + settings.CALL_MAX_DURATION_SECONDS
        while outcome.answer is None and time.perf_counter() < deadline:
            await asyncio.sleep(0.5)
        await asyncio.sleep(HANGUP_GRACE_SECONDS)

    # ---- Record and hang up ----
    try:
        await session.aclose()
    except Exception as exc:  # pragma: no cover - closing must not lose the record
        logger.warning(f"Could not close the session cleanly: {exc}")

    if is_test:
        logger.info(
            f"TEST CALL ended answer={outcome.answer} human_spoke={outcome.human_spoke} "
            f"turns={outcome.turns} — nothing recorded"
        )
    else:
        await _record(session_factory, occurrence_id, metadata, outcome, started, answered=True)
    await db_engine.dispose()
    await _hang_up(ctx)


async def _hang_up(ctx: JobContext) -> None:
    """
    End the call for everyone in it.

    The problem this fixes: closing the agent's session only stops the agent
    talking. The phone stays connected, silent, until the carrier's hard limit
    (CALL_MAX_DURATION_SECONDS) cuts it, and every one of those seconds is
    billed. Amma would also be left holding a silent line, wondering if
    someone is still there. Deleting the room disconnects every participant,
    which is what puts the phone down.

    Never raises: by the time this runs the reminder is answered and recorded,
    and a failed hang-up must not turn that into a crashed job.
    """
    try:
        await ctx.delete_room()
    except Exception as exc:  # pragma: no cover - the line is cut at max duration anyway
        logger.warning(f"Could not hang up room {ctx.room.name}: {exc}")


async def _record(
    session_factory,
    occurrence_id: uuid.UUID,
    metadata: dict,
    outcome: CallOutcome,
    started: float,
    *,
    answered: bool,
) -> None:
    """
    Write what the call cost and whether a person was really on it.

    Wrapped so that a failure here cannot take the worker down: the call has
    already happened, and losing the accounting row is much cheaper than a
    crashed worker that stops answering the next reminder.
    """
    duration = time.perf_counter() - started
    logger.info(
        f"CALL ended occurrence={occurrence_id} answer={outcome.answer} "
        f"human_spoke={outcome.human_spoke} turns={outcome.turns} "
        f"duration={duration:.1f}s"
    )
    try:
        from app.services.call_accounting import record_call_outcome

        await record_call_outcome(
            session_factory,
            occurrence_id=occurrence_id,
            sip_call_id=metadata.get("sip_call_id"),
            duration_seconds=duration,
            human_spoke=outcome.human_spoke,
            answered=answered,
        )
    except Exception as exc:
        logger.error(f"Could not record the call outcome: {exc}")


if __name__ == "__main__":
    # agent_name is what makes this worker explicit-dispatch only. Without it
    # the worker would accept every room on the server, reminder or restaurant,
    # which is the one thing this separation exists to prevent.
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            agent_name=get_settings().CALL_AGENT_NAME,
        )
    )
