"""Run the isolated Nyx process through the host API."""

import asyncio
import contextlib
import json
import os
import runpy
import sqlite3
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.enums import EventType
from nyx.tools.file_io import build_file_io_tool

SUPPORT = runpy.run_path(str(Path(__file__).with_name("nyx-p5-conversation-e2e.py")))
MODEL_KEY = "NYX_FIXTURE_SANDBOX_ENDPOINT_KEY"
REPLY = "沙箱回执：白鹭书店。"


@contextmanager
def configured_model(host):
    calls = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            raw = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers["Authorization"] == "Bearer fixture"
            assert self.path == "/v1/chat/completions"
            calls.append(raw)
            content = {
                "decision": "reply", "think": "核对沙箱对话。", "speak": REPLY,
                "needs_continuation": False, "next_action": "answer",
                "importance": "normal", "summary": "沙箱的共读约定。",
                "topics": ["共读"], "entities": [], "facts": [], "is_correction": False,
                "evidence_event_ids": [], "patches": [],
            }
            payload = {
                "id": "fixture-call", "object": "chat.completion", "created": 0,
                "model": "sandbox-fixture", "choices": [{"index": 0,
                    "message": {"role": "assistant", "content": json.dumps(content)},
                    "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40},
            }
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server, patch.dict(
        os.environ, {MODEL_KEY: "fixture"},
    ):
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        host.config.llm.api_key_env = MODEL_KEY
        host.config.llm.model = "sandbox-fixture"
        host.config.llm.base_url = f"http://127.0.0.1:{server.server_port}/v1"
        host.config.llm.max_retries = 0
        host.config.llm.timeout = 3
        try:
            yield calls
        finally:
            server.shutdown()
            server_thread.join()


async def main():
    with TemporaryDirectory(prefix="nyx-sandbox-e2e-") as directory:
        folder = Path(directory)
        async with SUPPORT["fixture"](folder, SUPPORT["Model"](), fast=True) as (app, api, _):
            host = app.host
            assert host is not None
            host.config.vision.enabled = True
            host.config.onebot.enabled = True
            host.config.exploration.web_enabled = True

            real_text = "这是一条仅正式角色可见的标记。"
            sandbox_text = "这是一条仅沙箱可见的标记。"
            real = await SUPPORT["send"](api, real_text)
            await SUPPORT["settled"](app, [real])
            with configured_model(host) as calls:
                async def get(method, path, status=200, **kwargs):
                    res = await api.request(method, path, timeout=60, **kwargs)
                    assert res.status_code == status, (res.status_code, res.text)
                    return res.json()

                await get("PUT", "/api/sandbox/visibility", json={"visible": True}, status=409)
                host.desktop_heartbeat()
                desktop = {"X-Nyx-Client": "desktop", "Host": api.headers["Host"]}
                await get("PUT", "/api/sandbox/visibility", json={"visible": True}, headers=desktop)
                assert not host.desktop_observation_enabled()
                assert await host.observe({"sample_id": "hidden-sandbox"}, desktop=True) == 0
                await get("PUT", "/api/sandbox/visibility", json={"visible": False}, headers=desktop)
                assert host.desktop_observation_enabled()
                initial = await get("POST", "/api/sandbox")
                assert real_text not in json.dumps(initial, ensure_ascii=False)
                assert initial["started_at"] == initial["now"]
                base = "/api/sandbox/" + initial["session"]
                await get("GET", "/api/sandbox/" + str(uuid4()), status=404)
                await get("POST", base + "/chat", json={"message": "  ", "request_id": str(uuid4())}, status=422)
                request = {"message": sandbox_text, "request_id": str(uuid4())}
                result = await get("POST", base + "/chat", json=request)
                messages = result["messages"]
                assert any(event["content"].get("message") == sandbox_text for event in messages)
                assert any(event["content"].get("content") == REPLY for event in messages), messages
                assert all(event["timestamp"] == initial["now"] for event in messages)
                count = len(calls)
                repeated = await get("POST", base + "/chat", json=request)
                assert repeated["messages"] == messages and len(calls) == count
                assert result["eval"] and result["tokens"]["total_tokens"] > 0
                prompt = await get("GET", base + f"/eval/{result['eval'][0]['id']}/prompt")
                assert prompt and real_text not in json.dumps(prompt, ensure_ascii=False)
                assert all("local_search" not in [tool["function"]["name"] for tool in call.get("tools", [])] for call in calls)
                tick = {"request_id": str(uuid4())}
                advanced = await get("POST", base + "/tick", json=tick)
                assert advanced["now"] - initial["now"] == 3600
                assert (await get("POST", base + "/tick", json=tick))["now"] == advanced["now"]
                assert (await get("GET", base))["now"] == advanced["now"]
                assert isinstance(advanced["activities"], list) and advanced["desires"]["values"]
                workdir = Path(host.sandbox._directory.name)
                with contextlib.closing(sqlite3.connect(workdir / "nyx.db")) as connection:
                    kinds = {json.loads(content)["tick_type"] for (content,) in connection.execute(
                        "SELECT content FROM event_log WHERE type='clock_tick'"
                    )}
                assert {"schedule_block_start", "desire_eval", "reflection_check"} <= kinds
                assert (await get("POST", "/api/sandbox"))["session"] == initial["session"]
                assert [event.id for event in await app.bus.recent_in_order((EventType.USER_MESSAGE,), 10)] == [real]
                assert not any(real_text in json.dumps(call, ensure_ascii=False) for call in calls)

            workspace = folder / "sandbox-workspace"
            workspace.mkdir()
            witness = folder / "outside.txt"
            witness.write_text("original", encoding="utf-8")
            tool = build_file_io_tool(workspace, confined=True)
            for action, path in (("read", str(witness)), ("write", "../outside.txt"), ("list", str(folder))):
                try:
                    await tool.handler(action=action, path=path, content="changed")
                except ValueError:
                    pass
                else:
                    raise AssertionError((action, path))
            assert witness.read_text(encoding="utf-8") == "original"
            await tool.handler(action="write", path="inside.txt", content="isolated")
            assert (await tool.handler(action="read", path="inside.txt"))["content"] == "isolated"
            workdir = Path(host.sandbox._directory.name)
            assert workdir.is_dir()
        assert not workdir.exists()
    print("PASS: isolated model, chat, clock, evaluation, and confined files")


if __name__ == "__main__":
    asyncio.run(main())