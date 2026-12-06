import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import websockets
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.voice.gemini_live import GeminiLivePcClient, PcSettings


class LiveRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_dropped_connection_reconnects_without_replaying_tool(self):
        connections = 0
        setups = []
        async def server(ws):
            nonlocal connections
            connections += 1
            setups.append(json.loads(await ws.recv()))
            await ws.send('{"setupComplete":{}}')
            if connections == 1:
                await ws.send('{"toolCall":{"functionCalls":[{"name":"fixture","id":"1"}]}}')
                self.assertIn("toolResponse", json.loads(await ws.recv()))
                ws.transport.abort()
            else:
                await ws.send('{"serverContent":{"outputTranscription":{"text":"recovered","finished":true}}}')

        client = GeminiLivePcClient()
        client.on_tool_call = Mock(return_value={"ok": True})
        client.on_reconnecting = Mock()
        client.on_error = Mock()
        client.on_output_transcript = Mock()
        client.on_disconnected = Mock()
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with patch("src.voice.gemini_live.WS_BASE", f"ws://127.0.0.1:{port}"), patch("src.voice.gemini_live.RECONNECT_DELAYS", (0,)):
                await asyncio.wait_for(client.run_session(PcSettings(api_key="test")), 5)
        self.assertEqual(len(setups), 2)
        self.assertTrue(all("setup" in msg for msg in setups))
        client.on_tool_call.assert_called_once()
        client.on_reconnecting.assert_called_once_with(1, 1)
        client.on_output_transcript.assert_called_once_with("recovered", True)
        client.on_disconnected.assert_called_once()
        client.on_error.assert_not_called()

    async def test_local_1011_timeout_has_finite_retries_and_one_final_error(self):
        client = GeminiLivePcClient()
        timeout = ConnectionClosedError(None, Close(1011, "keepalive ping timeout"))
        client._run_connection = AsyncMock(side_effect=timeout)
        client.on_error = Mock()
        with patch("src.voice.gemini_live.RECONNECT_DELAYS", (0, 0, 0)):
            await client.run_session(PcSettings(api_key="test"))
        self.assertEqual(client._run_connection.await_count, 4)
        client.on_error.assert_called_once()
        self.assertIn("Start Live", client.on_error.call_args.args[0])

    async def test_stop_interrupts_backoff(self):
        client = GeminiLivePcClient()
        client._run_connection = AsyncMock(side_effect=ConnectionResetError())
        client.on_reconnecting = lambda *_: client.stop()
        client.on_error = Mock()
        with patch("src.voice.gemini_live.RECONNECT_DELAYS", (60,)):
            await asyncio.wait_for(client.run_session(PcSettings(api_key="test")), 1)
        client._run_connection.assert_awaited_once()
        client.on_error.assert_not_called()

    async def test_policy_error_is_not_retried(self):
        client = GeminiLivePcClient()
        client._run_connection = AsyncMock(side_effect=ConnectionClosedError(Close(1008, "Invalid key"), None))
        client.on_error = Mock()
        await client.run_session(PcSettings(api_key="test"))
        client._run_connection.assert_awaited_once()
        client.on_error.assert_called_once()

    async def test_malformed_frames_and_bad_audio_do_not_kill_session(self):
        async def server(ws):
            await ws.recv()  # setup
            await ws.send('{"setupComplete":{}}')
            await ws.send(b"\xff\xfe\xfd")  # undecodable binary frame
            await ws.send("{not json")  # invalid JSON
            await ws.send('{"serverContent":{"modelTurn":{"parts":['
                          '{"inlineData":{"mimeType":"audio/pcm","data":"!!!not-base64!!!"}}]}}}')
            await ws.send('{"serverContent":{"outputTranscription":{"text":"still alive","finished":true}}}')
            await ws.close()

        client = GeminiLivePcClient()
        client.on_audio_out = Mock()
        client.on_output_transcript = Mock()
        client.on_error = Mock()
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with patch("src.voice.gemini_live.WS_BASE", f"ws://127.0.0.1:{port}"), patch("src.voice.gemini_live.RECONNECT_DELAYS", (0,)):
                await asyncio.wait_for(client.run_session(PcSettings(api_key="test")), 5)
        client.on_output_transcript.assert_called_once_with("still alive", True)
        client.on_audio_out.assert_not_called()
        client.on_error.assert_not_called()

    async def test_raising_audio_callback_does_not_kill_session(self):
        async def server(ws):
            await ws.recv()  # setup
            await ws.send('{"setupComplete":{}}')
            await ws.send('{"serverContent":{"modelTurn":{"parts":['
                          '{"inlineData":{"mimeType":"audio/pcm","data":"aGVsbG8="}}]}}}')
            await ws.send('{"serverContent":{"outputTranscription":{"text":"after crash","finished":true}}}')
            await ws.close()

        client = GeminiLivePcClient()
        client.on_audio_out = Mock(side_effect=RuntimeError("speaker died"))
        client.on_output_transcript = Mock()
        client.on_error = Mock()
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with patch("src.voice.gemini_live.WS_BASE", f"ws://127.0.0.1:{port}"), patch("src.voice.gemini_live.RECONNECT_DELAYS", (0,)):
                await asyncio.wait_for(client.run_session(PcSettings(api_key="test")), 5)
        client.on_audio_out.assert_called_once()
        client.on_output_transcript.assert_called_once_with("after crash", True)
        client.on_error.assert_not_called()

    async def test_server_error_401_is_not_retried(self):
        connections = 0
        async def server(ws):
            nonlocal connections
            connections += 1
            await ws.recv()  # setup
            await ws.send('{"setupComplete":{}}')
            await ws.send('{"error":{"code":401,"status":"UNAUTHENTICATED","message":"API key not valid"}}')
            await ws.close()

        client = GeminiLivePcClient()
        client.on_error = Mock()
        client.on_reconnecting = Mock()
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with patch("src.voice.gemini_live.WS_BASE", f"ws://127.0.0.1:{port}"), patch("src.voice.gemini_live.RECONNECT_DELAYS", (0, 0)):
                await asyncio.wait_for(client.run_session(PcSettings(api_key="test")), 5)
        self.assertEqual(connections, 1)
        client.on_reconnecting.assert_not_called()
        client.on_error.assert_called_once()
        self.assertIn("API key not valid", client.on_error.call_args.args[0])

    async def test_server_error_503_is_retried(self):
        connections = 0
        async def server(ws):
            nonlocal connections
            connections += 1
            await ws.recv()  # setup
            await ws.send('{"setupComplete":{}}')
            if connections == 1:
                await ws.send('{"error":{"code":503,"status":"UNAVAILABLE","message":"overloaded"}}')
            else:
                await ws.send('{"serverContent":{"outputTranscription":{"text":"recovered","finished":true}}}')
                await ws.close()

        client = GeminiLivePcClient()
        client.on_output_transcript = Mock()
        client.on_reconnecting = Mock()
        client.on_error = Mock()
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with patch("src.voice.gemini_live.WS_BASE", f"ws://127.0.0.1:{port}"), patch("src.voice.gemini_live.RECONNECT_DELAYS", (0,)):
                await asyncio.wait_for(client.run_session(PcSettings(api_key="test")), 5)
        self.assertEqual(connections, 2)
        client.on_reconnecting.assert_called_once_with(1, 1)
        client.on_output_transcript.assert_called_once_with("recovered", True)
        client.on_error.assert_not_called()
