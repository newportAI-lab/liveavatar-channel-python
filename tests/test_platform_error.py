import asyncio
import json

import pytest

from liveavatar_channel_sdk._ws_client import _AvatarWsClient
from liveavatar_channel_sdk.avatar_agent import AgentListener, _ListenerBridge


def test_platform_error_preserves_identity_through_bridge_and_legacy_once():
    async def run():
        calls = []

        class Old(AgentListener):
            async def on_error(self, code, message):
                calls.append((code, message))

        class Structured(AgentListener):
            async def on_platform_error(self, code, message, request_id):
                calls.append((code, message, request_id))

            async def on_error(self, code, message):
                calls.append(("unexpected-legacy", code, message))

        for code in ["SWITCH_VIDEO_PARTIAL_SUCCESS", "SWITCH_VIDEO_RESULT_UNKNOWN"]:
            raw = json.dumps({"event": "error", "requestId": "req-123", "data": {
                "code": code, "message": "detail"}})
            for listener in [Old(), Structured()]:
                client = _AvatarWsClient("ws://localhost", _ListenerBridge(listener), asyncio.Event())
                await client._handle_text(raw)
        assert calls == [
            ("SWITCH_VIDEO_PARTIAL_SUCCESS", "detail"),
            ("SWITCH_VIDEO_PARTIAL_SUCCESS", "detail", "req-123"),
            ("SWITCH_VIDEO_RESULT_UNKNOWN", "detail"),
            ("SWITCH_VIDEO_RESULT_UNKNOWN", "detail", "req-123"),
        ]
    asyncio.run(run())


def test_missing_fields_and_duck_typed_legacy_listener():
    async def run():
        calls = []

        class Legacy:
            async def on_error(self, code, message):
                calls.append(("legacy", code, message))

        class Structured(AgentListener):
            async def on_platform_error(self, code, message, request_id):
                calls.append(("structured", code, message, request_id))

        for listener in [Legacy(), Structured()]:
            client = _AvatarWsClient("ws://localhost", _ListenerBridge(listener), asyncio.Event())
            await client._handle_text('{"event":"error","data":{}}')
        assert calls == [
            ("legacy", None, "Unknown platform error"),
            ("structured", None, "Unknown platform error", None),
        ]
    asyncio.run(run())


@pytest.mark.parametrize("error_type", [RuntimeError, ValueError, TypeError])
def test_listener_exception_never_falls_back_or_prevents_next_frame(error_type, caplog):
    async def run():
        calls = []

        class Throwing(AgentListener):
            async def on_platform_error(self, code, message, request_id):
                calls.append((code, request_id))
                raise error_type("listener failure")

            async def on_error(self, code, message):
                calls.append(("unexpected-legacy", code))

        client = _AvatarWsClient("ws://localhost", _ListenerBridge(Throwing()), asyncio.Event())
        for request_id in ["one", "two"]:
            await client._handle_text(json.dumps({"event": "error", "requestId": request_id,
                                                  "data": {"code": "41001", "message": "invalid"}}))
        assert calls == [("41001", "one"), ("41001", "two")]
        assert caplog.messages.count("on_platform_error handler error: listener failure") == 2
    asyncio.run(run())


def test_listener_cancellation_propagates_without_legacy_fallback():
    async def run():
        calls = []

        class Cancelled(AgentListener):
            async def on_platform_error(self, code, message, request_id):
                calls.append((code, request_id))
                raise asyncio.CancelledError

            async def on_error(self, code, message):
                calls.append(("unexpected-legacy", code))

        client = _AvatarWsClient("ws://localhost", _ListenerBridge(Cancelled()), asyncio.Event())
        with pytest.raises(asyncio.CancelledError):
            await client._handle_text(json.dumps({
                "event": "error", "requestId": "cancelled",
                "data": {"code": "41001", "message": "invalid"},
            }))
        assert calls == [("41001", "cancelled")]
    asyncio.run(run())
