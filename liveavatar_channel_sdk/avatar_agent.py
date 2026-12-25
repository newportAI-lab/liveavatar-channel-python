"""AvatarAgent — single entry point for Live Avatar Channel SDK (Inbound mode).

Usage::

    class MyAgent(AgentListener):
        async def on_text_input(self, text: str, request_id: str) -> None:
            reply = await my_ai.chat(text)
            response_id = str(uuid.uuid4())
            await self.agent.send_response_start(request_id, response_id)
            await self.agent.send_response_chunk(request_id, response_id, 0, ts, reply)
            await self.agent.send_response_done(request_id, response_id)

    config = AvatarAgentConfig(api_key="sk-...", avatar_id="avatar-123")
    listener = MyAgent()
    agent = AvatarAgent(config, listener)
    listener.agent = agent
    await agent.start()
    # ... receive callbacks ...
    await agent.stop()
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
import httpx

from liveavatar_channel_sdk._ws_client import _AvatarWsClient
from liveavatar_channel_sdk.audio_frame import AudioFrame
from liveavatar_channel_sdk.message_builder import MessageBuilder
from liveavatar_channel_sdk.prompt_stream import PromptStream
from liveavatar_channel_sdk.resource_transition import ResourceTransitionData
from liveavatar_channel_sdk.response_lifecycle import _ResponseLifecycleCoordinator
from liveavatar_channel_sdk.response_state import ResponseStateEvent
from liveavatar_channel_sdk.response_stream import ResponseStream, _ResponseLifecycle
from liveavatar_channel_sdk.session_models import (
    ErrorCode,
    SessionStartError,
    SessionStartResult,
)
from liveavatar_channel_sdk.session_state import SessionState

logger = logging.getLogger(__name__)

_ERROR_CODE_MAP: dict[int, ErrorCode] = {
    40001: ErrorCode.NO_ORCHESTRATION_POD,
    40002: ErrorCode.NO_RENDERER_POD,
    40003: ErrorCode.SESSION_START_FAILED,
    40004: ErrorCode.PRINCIPAL_UNIDENTIFIED,
    40005: ErrorCode.CONCURRENCY_LIMIT_EXCEEDED,
    40006: ErrorCode.QUOTA_EXHAUSTED,
    40007: ErrorCode.SESSION_ACCESS_DENIED,
}

_VOICE_CONFIG_KEY_MAP = {
    "similarity_boost": "similarityBoost",
}


def _serialize_voice_config(voice_config: dict[str, int | float | None]) -> dict:
    return {
        _VOICE_CONFIG_KEY_MAP.get(key, key): value
        for key, value in voice_config.items()
        if value is not None
    }


# ------------------------------------------------------------------
# AgentListener
# ------------------------------------------------------------------


class AgentListener:
    """Callback interface for receiving protocol events.

    All methods have default no-op implementations — override only
    the ones you need.  ``on_text_input`` is the core callback.
    """

    async def on_text_input(self, text: str, request_id: str) -> None:
        """User text input received (typing or platform ASR result)."""

    async def on_session_init(self, session_id: str, user_id: str) -> None:
        """Handshake complete (SDK already replied ``session.ready``)."""

    async def on_session_state(self, state: SessionState) -> None:
        """Session state changed (IDLE / LISTENING / SPEAKING / ...)."""

    async def on_resource_transition(self, data: ResourceTransitionData) -> None:
        """Renderer is about to switch from one video resource to another.

        This is a one-way notification from the platform. Returning from this
        callback does not acknowledge, cancel, or influence the renderer switch.
        Use it for logging, analytics, business synchronization, or preparing
        agent-side context for the next resource.
        """

    async def on_session_closing(self, reason: str | None) -> None:
        """Platform is about to close the connection (e.g. timeout)."""

    async def on_idle_trigger(self, reason: str, idle_time_ms: int) -> None:
        """Platform detected prolonged user inactivity."""

    async def on_scene_ready(self) -> None:
        """Frontend avatar scene is ready for conversation."""

    async def on_audio_frame(self, frame: AudioFrame) -> None:
        """Raw binary audio frame received (Developer ASR mode only)."""

    async def on_error(self, code: str | None, message: str) -> None:
        """Error from platform or transport. A missing platform code remains None."""

    async def on_platform_error(self, code: str | None, message: str, request_id: str | None) -> None:
        """Correlated feedback. Partial acceptance must not trigger a whole-request retry.

        Delegates once to the legacy callback unless overridden. Missing IDs remain None.
        """
        await self.on_error(code, message)

    async def on_closed(self, code: int, reason: str) -> None:
        """WebSocket connection closed."""

    async def on_response_state(self, event: ResponseStateEvent) -> None:
        """A response-specific lifecycle event was received."""


# ------------------------------------------------------------------
# AvatarAgentConfig
# ------------------------------------------------------------------


@dataclass
class AvatarAgentConfig:
    """Configuration for AvatarAgent.

    Required:
        api_key:     Platform API Key (server-side only).
        avatar_id:   Unique avatar identifier.

    Optional:
        base_url:           Platform base URL.
        sandbox:            Enable sandbox mode (X-Env-Sandbox header).
        timeout:            HTTP request + handshake timeout in seconds.
        developer_tts:      Developer provides TTS output.
        developer_asr:      Developer runs ASR + VAD.
        voice_id:           Override avatar default voice.
        voice_config:       Optional voice settings for /session/start.
        reconnect:          Enable auto-reconnect on disconnect (default True).
        reconnect_base_delay:  Base delay for exponential backoff (s).
        reconnect_max_delay:  Max delay for exponential backoff (s).
    """

    api_key: str
    avatar_id: str
    base_url: str = "https://facemarket.ai/vih/dispatcher"
    sandbox: bool = False
    timeout: float = 30.0
    developer_tts: bool = False
    developer_asr: bool = True
    voice_id: str | None = None
    voice_config: dict[str, int | float | None] | None = None
    external_audio_config: dict[str, int] | None = None
    reconnect: bool = True
    reconnect_base_delay: float = 1.0
    reconnect_max_delay: float = 60.0
    # Optional model name string (e.g. normal, pet, 4k, cartoon); no model allowlist.
    # None omits rendererProfile. Empty or whitespace-only strings are sent unchanged
    # and the platform treats them as unspecified.
    renderer_profile: str | None = None


# ------------------------------------------------------------------
# AvatarAgent
# ------------------------------------------------------------------


class AvatarAgent:
    """Single entry point for the Live Avatar Channel SDK.

    Encapsulates REST session management, WebSocket transport, automatic
    handshake, and all protocol send methods.
    """

    def __init__(self, config: AvatarAgentConfig, listener: AgentListener) -> None:
        self._config = config
        self._listener = listener
        self._ws_client: _AvatarWsClient | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._session_id: str | None = None
        self._session_init_event = asyncio.Event()
        self._response_lifecycle = _ResponseLifecycle(self._send_response_json)
        self._inbound_response_lifecycle = _ResponseLifecycleCoordinator()

    # -- lifecycle ---------------------------------------------------------

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def is_running(self) -> bool:
        return self._ws_client is not None and self._session_init_event.is_set()

    async def start(self) -> SessionStartResult:
        """Start a session: REST /session/start → WS connect → wait for
        session.init → auto-reply session.ready.

        Returns SessionStartResult.  Blocks until handshake completes
        (timeout controlled by config.timeout, default 30 s).
        """
        if self._http_client is not None:
            raise RuntimeError("Already started — call stop() first")

        self._session_init_event.clear()
        await self._inbound_response_lifecycle.reset()

        # 1. Create HTTP client
        headers = {"Authorization": f"Bearer {self._config.api_key}"}
        if self._config.sandbox:
            headers["X-Env-Sandbox"] = "true"
        self._http_client = httpx.AsyncClient(
            base_url=self._config.base_url,
            headers=headers,
            timeout=httpx.Timeout(self._config.timeout),
        )

        # 2. REST call
        result = await self._rest_start()

        if result.agent_ws_url is None:
            await self._http_client.aclose()
            self._http_client = None
            raise RuntimeError(
                "agentWsUrl not present in /session/start response — "
                "is Inbound mode enabled for this avatar?"
            )

        # 3. Connect WebSocket
        self._session_id = result.session_id
        self._ws_client = _AvatarWsClient(
            url=result.agent_ws_url,
            callbacks=_ListenerBridge(
                self._listener,
                self._inbound_response_lifecycle,
                expected_session_id=result.session_id,
            ),
            session_init_event=self._session_init_event,
        )
        try:
            await self._ws_client.connect(reconnect=self._config.reconnect)

            # 4. Wait for session.init handshake
            await asyncio.wait_for(
                self._session_init_event.wait(),
                timeout=self._config.timeout,
            )
        except asyncio.TimeoutError:
            await self._cleanup_failed_start()
            raise RuntimeError(f"Timed out waiting for session.init after {self._config.timeout}s")
        except BaseException:
            await self._cleanup_failed_start()
            raise

        return result

    async def _cleanup_failed_start(self) -> None:
        ws_client = self._ws_client
        http_client = self._http_client
        self._ws_client = None
        self._http_client = None
        self._session_id = None
        if ws_client is not None:
            try:
                await ws_client.disconnect()
            except Exception as exc:
                logger.warning("Error disconnecting after failed start: %s", exc)
        if http_client is not None:
            try:
                await http_client.aclose()
            except Exception as exc:
                logger.warning("Error closing HTTP client after failed start: %s", exc)

    async def stop(self) -> None:
        """Idempotent stop: send ``session.stop`` over WS, then disconnect."""
        if self._ws_client is not None:
            try:
                await self._ws_client.send_json(MessageBuilder.session_stop())
            except Exception as exc:
                logger.warning("Error sending session.stop: %s", exc)
            try:
                await self._ws_client.disconnect()
            except Exception:
                pass
            self._ws_client = None

        await self._response_lifecycle.reset()
        await self._inbound_response_lifecycle.reset()

        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

        self._session_id = None

    async def _rest_start(self) -> SessionStartResult:
        assert self._http_client is not None
        body: dict = {
            "avatarId": self._config.avatar_id,
            "mode": "websocketAgent",
        }
        if self._config.voice_id is not None:
            body["voiceId"] = self._config.voice_id
        if self._config.voice_config:
            body["voiceConfig"] = _serialize_voice_config(self._config.voice_config)
        if self._config.renderer_profile is not None:
            if not isinstance(self._config.renderer_profile, str):
                raise ValueError("renderer_profile must be a string or None")
            body["rendererProfile"] = self._config.renderer_profile
        if self._config.external_audio_config is not None:
            _validate_external_audio_config(self._config.external_audio_config)
            body["externalAudioConfig"] = self._config.external_audio_config

        resp = await self._http_client.post("/v1/session/start", json=body)
        resp.raise_for_status()
        payload = resp.json()

        code = payload.get("code", -1)
        if code != 0:
            error_code = _ERROR_CODE_MAP.get(code, ErrorCode.SESSION_START_FAILED)
            raise SessionStartError(
                code=code,
                error_code=error_code,
                message=payload.get("message", "Unknown error"),
            )

        data = payload["data"]
        return SessionStartResult(
            session_id=data["sessionId"],
            sfu_url=data["sfuUrl"],
            user_token=data["userToken"],
            agent_token=data.get("agentToken"),
            agent_ws_url=data.get("agentWsUrl"),
        )

    def _require_ws(self) -> _AvatarWsClient:
        if self._ws_client is None:
            raise RuntimeError("Not connected — call start() first")
        return self._ws_client

    async def _send_response_json(self, message: dict) -> None:
        await self._require_ws().send_json(message)

    # -- send: Platform TTS ------------------------------------------------

    def response_stream(
        self,
        request_id: str,
        *,
        speed: float = 1.0,
        volume: float = 1.0,
        mood: str | None = None,
        metadata: dict | None = None,
        send_start: bool = True,
    ) -> ResponseStream:
        response_id = str(uuid.uuid4())
        start_message = None
        if send_start:
            start_message = MessageBuilder.response_start(
                request_id,
                response_id,
                speed,
                volume,
                mood,
                metadata,
            )
        return ResponseStream(
            self._response_lifecycle,
            self._inbound_response_lifecycle,
            lambda: self._session_id,
            request_id,
            response_id,
            start_message=start_message,
        )

    async def send_response_start(
        self,
        request_id: str,
        response_id: str,
        *,
        speed: float = 1.0,
        volume: float = 1.0,
        mood: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        if self._session_id is None:
            raise RuntimeError("Not connected — call start() first")
        pending = await self._inbound_response_lifecycle.register(
            self._session_id, request_id, response_id
        )
        try:
            await self._response_lifecycle.legacy_start(
                request_id,
                response_id,
                speed,
                volume,
                mood,
                metadata,
            )
        except BaseException as error:
            await self._inbound_response_lifecycle.rollback(pending, error)
            raise

    async def send_response_chunk(
        self,
        request_id: str,
        response_id: str,
        seq: int,
        timestamp: int,
        text: str,
        metadata: dict | None = None,
    ) -> None:
        await self._response_lifecycle.legacy_chunk(
            request_id,
            response_id,
            seq,
            timestamp,
            text,
            metadata,
        )

    async def send_response_done(
        self, request_id: str, response_id: str, metadata: dict | None = None
    ) -> None:
        await self._response_lifecycle.legacy_done(request_id, response_id, metadata)

    async def send_response_cancel(self, response_id: str) -> None:
        await self._response_lifecycle.legacy_cancel(response_id)

    # -- send: Developer TTS -----------------------------------------------

    async def send_response_audio_start(
        self, request_id: str, response_id: str, metadata: dict | None = None
    ) -> None:
        await self._require_ws().send_json(
            MessageBuilder.response_audio_start(request_id, response_id, metadata)
        )

    async def send_audio_frame(self, frame: AudioFrame) -> None:
        await self._require_ws().send_binary(frame.pack())

    async def send_response_audio_finish(
        self, request_id: str, response_id: str, metadata: dict | None = None
    ) -> None:
        await self._require_ws().send_json(
            MessageBuilder.response_audio_finish(request_id, response_id, metadata)
        )

    async def send_external_playback(self, request_id: str, response_id: str, frames) -> None:
        """平台 TTS 会话中的外部 PCM 轮。不改采样率，帧头仍声明 PCM 自己的格式。"""
        marker = {"purpose": "external"}
        await self.send_response_audio_start(request_id, response_id, marker)
        try:
            async for frame in frames:
                await self.send_audio_frame(frame)
        finally:
            await self.send_response_audio_finish(request_id, response_id, marker)

    # -- send: idle prompt audio (Developer TTS mode) ----------------------

    async def send_prompt_audio_start(self) -> None:
        await self._require_ws().send_json(MessageBuilder.response_audio_prompt_start())

    async def send_prompt_audio_finish(self) -> None:
        await self._require_ws().send_json(MessageBuilder.response_audio_prompt_finish())

    # -- send: Developer ASR / Omni -----------------------------------------

    async def send_voice_start(self, request_id: str, metadata: dict | None = None) -> None:
        await self._require_ws().send_json(MessageBuilder.input_voice_start(request_id, metadata))

    async def send_asr_partial(
        self, request_id: str, text: str, seq: int, metadata: dict | None = None
    ) -> None:
        await self._require_ws().send_json(
            MessageBuilder.input_asr_partial(request_id, text, seq, metadata)
        )

    async def send_voice_finish(self, request_id: str, metadata: dict | None = None) -> None:
        await self._require_ws().send_json(MessageBuilder.input_voice_finish(request_id, metadata))

    async def send_asr_final(
        self, request_id: str, text: str, metadata: dict | None = None
    ) -> None:
        await self._require_ws().send_json(
            MessageBuilder.input_asr_final(request_id, text, metadata)
        )

    # -- send: control -----------------------------------------------------

    async def send_interrupt(
        self,
        request_id: str | None = None,
        metadata: dict | None = None,
        *,
        interrupt_scope: str | None = None,
    ) -> None:
        """Interrupt voice, external audio, or both. See MessageBuilder.control_interrupt."""
        await self._require_ws().send_json(
            MessageBuilder.control_interrupt(request_id, metadata, interrupt_scope)
        )

    async def send_external_audio(self, pcm: bytes, *, timestamp_us: int = 0) -> None:
        if not isinstance(pcm, (bytes, bytearray)) or len(pcm) == 0 or len(pcm) % 2 != 0:
            raise ValueError("pcm must be non-empty S16LE bytes")
        sequence = getattr(self, "_external_audio_sequence", 0) + 1
        self._external_audio_sequence = sequence
        await self._require_ws().send_binary(
            encode_external_audio_frame(sequence, timestamp_us, bytes(pcm))
        )

    async def send_prompt(self, text: str, metadata: dict | None = None) -> None:
        await self._require_ws().send_json(MessageBuilder.system_prompt(text, metadata))

    def prompt_stream(
        self,
        request_id: str,
        *,
        response_id: str | None = None,
    ) -> PromptStream:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be non-empty")
        if response_id is None:
            response_id = str(uuid.uuid4())
        if not isinstance(response_id, str) or not response_id.strip():
            raise ValueError("response_id must be non-empty")
        return PromptStream(
            self._inbound_response_lifecycle,
            self._send_response_json,
            lambda: self._session_id,
            request_id,
            response_id,
        )

    # -- send: error -------------------------------------------------------

    async def send_error(
        self,
        code: str,
        message: str,
        request_id: str | None = None,
    ) -> None:
        await self._require_ws().send_json(MessageBuilder.error(code, message, request_id))

    # -- send: custom event -------------------------------------------------

    async def send_custom_event(
        self,
        request_id: str | None,
        event: str,
        data: dict | None = None,
    ) -> None:
        """Send a custom event not predefined in the standard protocol.

        The *event* string and *data* dict are passed through as-is.
        Use this for experimental or application-specific events
        without modifying the SDK.

        Args:
            request_id: Optional request identifier.
            event:      Event type name, e.g. ``"my.custom.event"``.
            data:       Event payload dict (must be JSON-serializable).
        """
        message: dict = {"event": event}
        if request_id is not None:
            message["requestId"] = request_id
        if data is not None:
            message["data"] = data
        await self._require_ws().send_json(message)


# ------------------------------------------------------------------
# Internal bridge — adapts AgentListener to _AgentCallbacks Protocol
# ------------------------------------------------------------------


class _ListenerBridge:
    """Forwards _AgentCallbacks to AgentListener, suppressing exceptions."""

    def __init__(
        self,
        listener: AgentListener,
        response_lifecycle: _ResponseLifecycleCoordinator | None = None,
        *,
        expected_session_id: str | None = None,
    ) -> None:
        self._listener = listener
        self._response_lifecycle = response_lifecycle or _ResponseLifecycleCoordinator()
        self._expected_session_id = expected_session_id

    async def on_session_init(self, session_id: str, user_id: str) -> None:
        if self._expected_session_id is not None and session_id != self._expected_session_id:
            raise ValueError(
                f"session.init ID {session_id!r} does not match REST session "
                f"{self._expected_session_id!r}"
            )
        try:
            await self._listener.on_session_init(session_id, user_id)
        except Exception as exc:
            logger.error("on_session_init error: %s", exc)

    async def on_session_state(self, state: SessionState) -> None:
        try:
            await self._listener.on_session_state(state)
        except Exception as exc:
            logger.error("on_session_state error: %s", exc)

    async def on_resource_transition(self, data: ResourceTransitionData) -> None:
        try:
            await self._listener.on_resource_transition(data)
        except Exception as exc:
            logger.error("on_resource_transition error: %s", exc)

    async def on_session_closing(self, reason: str | None) -> None:
        try:
            await self._listener.on_session_closing(reason)
        except Exception as exc:
            logger.error("on_session_closing error: %s", exc)

    async def on_text_input(self, text: str, request_id: str) -> None:
        try:
            await self._listener.on_text_input(text, request_id)
        except Exception as exc:
            logger.error("on_text_input error: %s", exc)

    async def on_idle_trigger(self, reason: str, idle_time_ms: int) -> None:
        try:
            await self._listener.on_idle_trigger(reason, idle_time_ms)
        except Exception as exc:
            logger.error("on_idle_trigger error: %s", exc)

    async def on_scene_ready(self) -> None:
        try:
            await self._listener.on_scene_ready()
        except Exception as exc:
            logger.error("on_scene_ready error: %s", exc)

    async def on_platform_error(self, code: str | None, message: str, request_id: str | None) -> None:
        try:
            callback = getattr(self._listener, "on_platform_error", None)
            if callback is None:
                await self._listener.on_error(code, message)
            else:
                await callback(code, message, request_id)
        except Exception as exc:  # noqa: BLE001 - Isolate arbitrary listener errors from message delivery.
            logger.error("on_platform_error handler error: %s", exc)

    async def on_error(self, code: str | None, message: str) -> None:
        try:
            await self._listener.on_error(code, message)
        except Exception as exc:
            logger.error("on_error handler error: %s", exc)

    async def on_audio_frame(self, frame: AudioFrame) -> None:
        try:
            await self._listener.on_audio_frame(frame)
        except Exception as exc:
            logger.error("on_audio_frame error: %s", exc)

    async def on_closed(self, code: int, reason: str) -> None:
        try:
            await self._listener.on_closed(code, reason)
        except Exception as exc:
            logger.error("on_closed error: %s", exc)

    async def on_response_state(self, event: ResponseStateEvent) -> None:
        if not await self._response_lifecycle.handle(event):
            return
        try:
            await self._listener.on_response_state(event)
        except Exception as exc:
            logger.error("on_response_state error: %s", exc)


def _validate_external_audio_config(config: dict) -> None:
    rate = int(config.get("sampleRate") or 0)
    channels = int(config.get("channels") or 0)
    if rate < 0 or channels < 0 or rate not in (0, 16000, 24000, 44100, 48000):
        raise ValueError("external_audio_config")


def encode_external_audio_frame(sequence: int, timestamp_us: int, pcm: bytes) -> bytes:
    return (
        b"EXAU"
        + bytes([1])
        + sequence.to_bytes(8, "big")
        + int(timestamp_us).to_bytes(8, "big", signed=True)
        + len(pcm).to_bytes(4, "big")
        + pcm
    )
