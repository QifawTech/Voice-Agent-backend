"""
Voice Agent Platform — Application Configuration

Loads all settings from environment variables / .env file using pydantic-settings.
Validates required fields at startup and provides typed access throughout the app.
"""

import os
import re
from functools import lru_cache
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        # APP_ENV_FILE lets the test suite load .env.test instead of the real
        # .env, so no test ever runs with production credentials. See testenv.py.
        env_file=os.environ.get("APP_ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )
    ## test 
    # ---- Application ----
    APP_NAME: str = "Voice Agent Platform"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    ENVIRONMENT: str = "development"

    # ---- Server ----
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # ---- PostgreSQL ----
    DATABASE_URL: str

    # ---- Redis ----
    REDIS_URL: str = "redis://localhost:6379/0"

    # ---- Security ----
    SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRY_MINUTES: int = 1440  # 24 hours

    # ---- CORS ----
    CORS_ORIGINS: str = "http://localhost:5173,http://localhost:3000"

    # ---- DeepSeek AI ----
    DEEPSEEK_API_KEY: str = "placeholder"
    DEEPSEEK_MODEL: str = "deepseek-chat"
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"

    # ---- Deepgram via OpenRouter (English STT + TTS) ----
    OPENROUTER_API_KEY: str = "placeholder"
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    DEEPGRAM_STT_MODEL: str = "deepgram/nova-3"
    DEEPGRAM_TTS_MODEL: str = "deepgram/flux-tts:free"
    DEEPGRAM_TTS_VOICE: str = "flux-meena-en"

    # ---- Sarvam AI (South Indian Languages STT/TTS) ----
    SARVAM_API_KEY: str = "placeholder"
    SARVAM_STT_MODEL: str = "saaras:v4"
    SARVAM_TTS_SPEAKER: str = "shreya"

    # ---- ElevenLabs (multilingual TTS — a selectable provider) ----
    # Switchable per account from the dashboard (voice_config.tts_provider =
    # "elevenlabs"). One voice id works across every language because the
    # ElevenLabs models are multilingual, so there is no per-language speaker
    # map the way Sarvam needs. Defaults below are only used when the account
    # picked ElevenLabs but set no explicit voice/model.
    ELEVENLABS_API_KEY: str = "placeholder"
    ELEVENLABS_MODEL: str = "eleven_multilingual_v2"
    ELEVENLABS_VOICE_ID: str = "21m00Tcm4TlvDq8ikWAM"

    # ---- LiveKit (Real-time Voice Agent) ----
    # LIVEKIT_URL: the address the WORKER uses to connect (internal/private on EC2).
    # LIVEKIT_PUBLIC_URL: the address handed to BROWSERS in the token response.
    #   On a single EC2 box the worker uses the private IP but the browser needs the
    #   public IP, so these differ. Empty public URL falls back to LIVEKIT_URL.
    LIVEKIT_URL: str = "ws://localhost:7880"
    LIVEKIT_PUBLIC_URL: str = ""
    LIVEKIT_API_KEY: str = "devkey"
    LIVEKIT_API_SECRET: str = "secret"

    # ---- Deepgram (Direct API — used by LiveKit agent) ----
    DEEPGRAM_API_KEY: str = "placeholder"

    # ---- Encryption ----
    ENCRYPTION_KEY: str = "dev-encryption-key-32bytes-long!!"

    # ---- SMTP (the reminder engine's first real channel) ----
    # Empty SMTP_HOST means "not configured": the email adapter then reports
    # itself unavailable and the engine records a skipped delivery instead of
    # pretending to have sent one. Tests never need real credentials.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    SMTP_FROM_NAME: str = "Reminders"
    SMTP_USE_TLS: bool = True  # STARTTLS on 587; set false only for port 25
    SMTP_TIMEOUT_SECONDS: int = 20

    # ---- Reminder engine ----
    # PUBLIC_BASE_URL is what the "mark it done" link in an email points at.
    # It must be reachable by the recipient, so localhost works only while you
    # are the recipient.
    PUBLIC_BASE_URL: str = "http://localhost:8000"

    # How far ahead occurrences are generated. Generating ahead is what makes
    # the "next 7 days" screen a plain query and stops an outage breaking the
    # chain — the nightly top-up is idempotent, so re-running it is free.
    REMINDER_HORIZON_DAYS: int = 60

    # Rows claimed per tick. At 500 due in the same minute this is the knob
    # that decides whether the backlog drains or grows.
    REMINDER_TICK_BATCH: int = 100

    # Sends in flight at once. Sequential sending cannot clear a 500-reminder
    # minute: at 200ms per email that is 100 seconds, which is longer than the
    # tick interval it has to finish inside.
    REMINDER_SEND_CONCURRENCY: int = 10

    # A row claimed but never finished — the process died mid-send — is handed
    # back after this long. Without this, a crash strands reminders in
    # 'claimed' and nothing ever looks at them again.
    REMINDER_CLAIM_TIMEOUT_MINUTES: int = 10

    # Hour (UTC) of the nightly top-up. 18:00 UTC is 23:30 IST — after the
    # evening medicine reminders have gone out, before midnight.
    REMINDER_TOPUP_HOUR_UTC: int = 18

    # ---- Telephony (the reminder engine's call channel) ----
    # Amma has a basic phone. No email, no app, no English. Until the engine
    # can ring a telephone, the one person Nudge exists for cannot be reached
    # at all — which is the whole of what this block turns on.
    #
    # Empty SIP_OUTBOUND_TRUNK_ID means "not configured": the voice adapter
    # then reports itself unavailable, the ladder skips the call rung and the
    # reminder still arrives by email, with a skipped delivery saying why.
    # Nothing here has a usable default, and that is deliberate — a half-set
    # trunk id that silently fails is worse than an obviously empty one.
    SIP_OUTBOUND_TRUNK_ID: str = ""

    # The number the call appears to come from. The trunk already knows which
    # numbers it owns; this picks one when it owns several, and is what the
    # recipient sees. Shown to an 82-year-old deciding whether to answer, so
    # it matters more than it looks.
    SIP_FROM_NUMBER: str = ""

    # Only used by scripts/provision_sip_trunk.py, which registers the trunk
    # with LiveKit once. The running engine never reads them — it works from
    # the trunk id above.
    SIP_TRUNK_ADDRESS: str = ""
    SIP_TRUNK_USERNAME: str = ""
    SIP_TRUNK_PASSWORD: str = ""
    SIP_TRUNK_TRANSPORT: str = "udp"  # VoiceLink's LiveKit guide prefers UDP

    # How long to let the phone ring before giving up on this rung. 30 seconds
    # is about six rings: long enough for someone to reach the phone, short
    # enough that the ladder still has time to try WhatsApp and email inside
    # the reminder's grace window.
    CALL_RINGING_TIMEOUT_SECONDS: int = 30

    # A hard ceiling on one call, enforced by LiveKit rather than trusted to
    # the agent. A reminder conversation is four sentences; anything still
    # running at three minutes is a loop, and a loop that dials is a loop that
    # spends money.
    CALL_MAX_DURATION_SECONDS: int = 180

    # The explicit dispatch name of the reminder worker. Explicit, so a
    # reminder call can never be picked up by the restaurant agent: that
    # worker takes any room offered to it, and a confused restaurant agent
    # phoning somebody's mother is the one failure worth designing out.
    CALL_AGENT_NAME: str = "nudge-reminder"

    # Longest the tick will wait for a call to be answered before treating the
    # rung as silence. Must stay under the five-minute escalation wait, or the
    # tick blocks the other reminders due in the same minute.
    CALL_PLACE_TIMEOUT_SECONDS: int = 60

    # Rupees per minute, used only to fill the delivery log's cost column so
    # phase 8 has something to cap spend against. Set it to what the carrier
    # actually charges; 0 leaves the column empty rather than inventing it.
    CALL_COST_PER_MINUTE: float = 0.0

    # ---- WhatsApp: Meta Cloud API (reminder engine, phase 4) ----
    #
    # None of these have a usable default, on purpose. A half-configured
    # WhatsApp sender is worse than none: a message that fails Meta's checks
    # still counts against the number's quality score, and a number with a bad
    # enough score is blocked along with every account sending through it.
    #
    # The phone number id is NOT the phone number. It is the id Meta assigns to
    # a number inside a WhatsApp Business Account, and it is what the send URL
    # is built from.
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""

    # The WhatsApp Business Account the number belongs to. Templates are
    # approved per account, not per number, so this is what the approval sync
    # reads (services/whatsapp_approvals.py). Empty is allowed: WhatsApp still
    # sends, using only the templates known before syncing existed.
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""

    # How often the scheduler re-reads template approvals from Meta, in
    # minutes. 0 turns the periodic sync off (the dashboard button and the
    # template webhook still work). Read-only at Meta.
    WHATSAPP_TEMPLATE_SYNC_MINUTES: int = 360

    # After this many hours without a successful sync, the approvals are
    # called stale: still used, but the dashboard and the preview say so.
    WHATSAPP_TEMPLATE_STALE_HOURS: int = 48

    # ---- Sales Assistant: uploaded photos and PDFs ----
    # "local" keeps them in SALES_MEDIA_DIR (development). "s3" keeps them in
    # SALES_S3_BUCKET (production), because a container's own disk is wiped on
    # every deploy. Production refuses uploads unless this is "s3".
    SALES_STORAGE_BACKEND: str = "local"
    SALES_MEDIA_DIR: str = "storage/sales_media"
    SALES_S3_BUCKET: str = ""
    SALES_S3_PREFIX: str = "sales-media"
    SALES_S3_REGION: str = ""

    # Graph API version in the send URL. Pinned rather than "latest", because
    # Meta retires versions on a schedule and an unpinned client starts failing
    # on a date nobody chose.
    WHATSAPP_API_VERSION: str = "v21.0"

    # Where WhatsApp's API lives. Only for a full simulation on one machine:
    # point it at a stand-in Meta server on localhost, and the real API and
    # sales worker run end to end without messaging anyone. Anything other
    # than Meta's own address or this machine is refused at startup, so a
    # typo in production cannot hand customers' messages and the access
    # token to someone else's server.
    WHATSAPP_GRAPH_BASE_URL: str = "https://graph.facebook.com"

    @field_validator("WHATSAPP_GRAPH_BASE_URL")
    @classmethod
    def _graph_base_is_meta_or_local(cls, v: str) -> str:
        v = (v or "").strip().rstrip("/") or "https://graph.facebook.com"
        if v == "https://graph.facebook.com" or re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:\d+)?", v):
            return v
        raise ValueError(
            "WHATSAPP_GRAPH_BASE_URL must be https://graph.facebook.com, or "
            "http://localhost:<port> for a simulation on this machine."
        )

    # The string Meta echoes back when the webhook is first subscribed. Any
    # value, as long as it matches what is typed into the Meta dashboard.
    WHATSAPP_VERIFY_TOKEN: str = ""

    # The app secret, used to check X-Hub-Signature-256 on every inbound
    # webhook. Without it the endpoint would accept anything that knows the
    # URL — and what the webhook accepts can close somebody's medicine
    # reminder or opt them out of being reminded at all.
    WHATSAPP_APP_SECRET: str = ""

    # How long the send waits on Meta before giving up and letting the ladder
    # climb. Must stay well under the escalation wait between rungs.
    WHATSAPP_TIMEOUT_SECONDS: int = 20

    # Rupees per conversation, for the delivery log's cost column, same as
    # CALL_COST_PER_MINUTE. 0 leaves the column empty rather than inventing it.
    WHATSAPP_COST_PER_MESSAGE: float = 0.0

    @property
    def smtp_configured(self) -> bool:
        """Whether the email channel has enough settings to send anything."""
        return bool(self.SMTP_HOST and self.SMTP_FROM)

    @property
    def whatsapp_configured(self) -> bool:
        """
        Whether the WhatsApp channel could send right now.

        Both halves are required: the number id says where to send from, the
        token says we are allowed to. Either one missing means every send
        would fail at Meta, so the channel reports itself unconfigured and the
        ladder skips the rung instead.

        False is a normal state, not an error. It is what the platform looks
        like for the two to four weeks Meta business verification takes.
        """
        return bool(self.WHATSAPP_PHONE_NUMBER_ID and self.WHATSAPP_ACCESS_TOKEN)

    @property
    def whatsapp_webhook_configured(self) -> bool:
        """
        Whether inbound WhatsApp can be accepted.

        Separate from sending on purpose. Meta verifies the webhook URL before
        the number is live, so these two arrive at different times, and the
        webhook must refuse every request until the app secret is set rather
        than fall back to trusting unsigned payloads.
        """
        return bool(self.WHATSAPP_VERIFY_TOKEN and self.WHATSAPP_APP_SECRET)

    @property
    def calling_configured(self) -> bool:
        """
        Whether the call channel could dial a phone right now.

        One setting decides it: the trunk id. Everything else about a call —
        the number it comes from, the ring timeout — has a working default or
        is optional, but without a registered outbound trunk LiveKit has no
        route to the phone network and the dial fails at the first attempt.

        False is a normal state, not an error. It is what the platform looks
        like while the carrier's KYC is still being processed.
        """
        return bool(self.SIP_OUTBOUND_TRUNK_ID)

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a list."""
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

    @property
    def is_development(self) -> bool:
        """Check if running in development mode."""
        return self.ENVIRONMENT == "development"

    @property
    def is_production(self) -> bool:
        """Check if running in production mode."""
        return self.ENVIRONMENT == "production"


@lru_cache
def get_settings() -> Settings:
    """
    Get cached application settings.

    Uses lru_cache so the .env file is only read once,
    and the same Settings instance is reused across the app.
    """
    return Settings()
