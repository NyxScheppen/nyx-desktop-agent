"""Design and synthesize Nyx's fixed voice in Alibaba Cloud Model Studio."""

import asyncio
import base64
import binascii
import json
import os
import re
from uuid import uuid4

import httpx
from pydantic import BaseModel, ValidationError
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from nyx.policy import policy


class SpeechUnavailable(RuntimeError):
    pass


class SpeechNotConfigured(SpeechUnavailable):
    pass


class _VoiceOutput(BaseModel):
    voice_id: str
    preview_audio: dict[str, str | int]


class _DesignResponse(BaseModel):
    output: _VoiceOutput


class _EventHeader(BaseModel):
    task_id: str
    event: str


class _SpeechEvent(BaseModel):
    header: _EventHeader


def _event(frame: str, task_id: str) -> str:
    header = _SpeechEvent.model_validate_json(frame).header
    if header.task_id != task_id or header.event == "task-failed":
        raise SpeechUnavailable
    return header.event


class SpeechClient:
    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(
            policy("speech", "dashscope.max_concurrent", int)
        )

    def _connection(self) -> tuple[str, dict[str, str]]:
        key = os.environ.get(policy("speech", "dashscope.api_key_env", str), "").strip()
        workspace = os.environ.get(
            policy("speech", "dashscope.workspace_env", str), ""
        ).strip()
        if not key or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", workspace) is None:
            raise SpeechNotConfigured
        host = policy("speech", "dashscope.host", str).format(workspace=workspace)
        return host, {"Authorization": f"Bearer {key}"}

    async def design(self, description: str, preview_text: str) -> tuple[str, bytes]:
        host, headers = self._connection()
        timeout = policy("speech", "dashscope.timeout_seconds", int)
        sample_rate = policy("speech", "dashscope.sample_rate", int)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    f"https://{host}" + policy("speech", "dashscope.design_path", str),
                    headers=headers,
                    json={
                        "model": policy("speech", "dashscope.design_model", str),
                        "input": {
                            "action": "create_voice",
                            "target_model": policy("speech", "dashscope.model", str),
                            "voice_prompt": description,
                            "preview_text": preview_text,
                            "prefix": policy("speech", "preview.prefix", str),
                        },
                        "parameters": {
                            "sample_rate": sample_rate,
                            "response_format": "wav",
                        },
                    },
                )
                response.raise_for_status()
            designed = _DesignResponse.model_validate_json(response.content).output
            audio = designed.preview_audio.get("data")
            if not isinstance(audio, str) or not designed.voice_id:
                raise SpeechUnavailable
            preview = base64.b64decode(audio, validate=True)
            if not preview.startswith(b"RIFF") or preview[8:12] != b"WAVE":
                raise SpeechUnavailable
            return designed.voice_id, preview
        except (httpx.HTTPError, ValidationError, binascii.Error) as error:
            raise SpeechUnavailable from error

    async def synthesize(self, text: str, *, voice: str | None = None) -> bytes:
        host, headers = self._connection()
        if voice is None:
            voice = os.environ.get(
                policy("speech", "dashscope.voice_env", str), ""
            ).strip()
        model = policy("speech", "dashscope.model", str)
        if not voice.startswith(f"{model}-vd-"):
            raise SpeechNotConfigured
        if self._slots.locked():
            raise SpeechUnavailable
        url = f"wss://{host}" + policy("speech", "dashscope.synthesis_path", str)
        task_id = uuid4().hex
        timeout = policy("speech", "dashscope.timeout_seconds", int)
        max_audio = policy("speech", "dashscope.max_audio_bytes", int)

        def command(action: str, payload: dict[str, object]) -> str:
            return json.dumps({
                "header": {"action": action, "task_id": task_id, "streaming": "duplex"},
                "payload": payload,
            }, ensure_ascii=False)

        try:
            async with (
                self._slots,
                asyncio.timeout(timeout),
                connect(url, additional_headers=headers, close_timeout=0) as socket,
            ):
                await socket.send(command("run-task", {
                    "task_group": "audio",
                    "task": "tts",
                    "function": "SpeechSynthesizer",
                    "model": model,
                    "parameters": {
                        "voice": voice,
                        "text_type": "PlainText",
                        "format": "mp3",
                        "sample_rate": policy("speech", "dashscope.sample_rate", int),
                    },
                    "input": {},
                }))
                started = await socket.recv()
                if (
                    not isinstance(started, str)
                    or _event(started, task_id) != "task-started"
                ):
                    raise SpeechUnavailable
                await socket.send(command("continue-task", {"input": {"text": text}}))
                await socket.send(command("finish-task", {"input": {}}))
                audio = bytearray()
                async for frame in socket:
                    if isinstance(frame, bytes):
                        audio.extend(frame)
                        if len(audio) > max_audio:
                            raise SpeechUnavailable
                    elif _event(frame, task_id) == "task-finished":
                        if audio:
                            return bytes(audio)
                        break
                raise SpeechUnavailable
        except (OSError, TimeoutError, WebSocketException, ValidationError) as error:
            raise SpeechUnavailable from error
