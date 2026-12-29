"""Receive-path regression for optional duration and unknown-field compatibility."""
import asyncio
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from liveavatar_channel_sdk._ws_client import _AvatarWsClient
from liveavatar_channel_sdk.resource_transition import ResourceTransitionData


class ResourceTransitionCompatibilityTest(IsolatedAsyncioTestCase):
    async def test_receive_duration_is_optional_without_changing_callback(self):
        seen = []

        async def on_resource_transition(data):
            seen.append(data)

        client = _AvatarWsClient("ws://unused.invalid", SimpleNamespace(on_resource_transition=on_resource_transition), asyncio.Event())
        values = [12500, 2**63 - 1, None, 0, -1, True, False, "12500", 1.5, 12500.0, {}, [1, {}], 2**63]
        for value in values:
            payload = {"previousResourceId": "a", "nextResourceId": "b", "message": "ok", "nextDurationMs": value, "futureData": {"nested": []}}
            await client._handle_text(json.dumps({"event": "scene.resourceTransition", "data": payload, "futureEnvelope": []}))
        await client._handle_text(json.dumps({"event": "scene.resourceTransition", "data": {"previousResourceId": "a", "nextResourceId": "b"}}))
        self.assertEqual(len(seen), len(values) + 1)
        self.assertEqual([item.next_duration_ms for item in seen], [12500, 2**63 - 1] + [None] * (len(values) - 1))
        self.assertTrue(all(item.has_required_resource_ids() for item in seen))
        self.assertEqual(ResourceTransitionData("a", "b", "old-positional").message, "old-positional")
        self.assertIsNone(ResourceTransitionData("a", "b", "old-positional").next_duration_ms)
