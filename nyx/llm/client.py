from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, BaseMessage

from nyx.config import ConfigError, LlmConfig
from nyx.policy import PolicyError, policy
from nyx.types import LlmMessage, LLMOutput


def _extract_tokens(response: AIMessage) -> tuple[int, int]:
    """从 AIMessage 抽 `(prompt_tokens, completion_tokens)`；抽不到 `(0, 0)`。

    优先 `usage_metadata`（langchain-core 1.x 规范字段
    `input_tokens`/`output_tokens`），回退
    `response_metadata["token_usage"]`（OpenAI 兼容 provider 的
    `prompt_tokens`/`completion_tokens`）。纯函数，可单测。
    """
    usage = getattr(response, "usage_metadata", None)
    if usage:
        prompt = usage.get("input_tokens", 0) or 0
        completion = usage.get("output_tokens", 0) or 0
        if prompt or completion:
            return int(prompt), int(completion)
    token_usage = cast(
        dict[str, Any],
        (response.response_metadata or {}).get("token_usage") or {},
    )
    prompt = token_usage.get("prompt_tokens", 0) or 0
    completion = token_usage.get("completion_tokens", 0) or 0
    return int(prompt), int(completion)


def _to_lc(m: LlmMessage) -> BaseMessage:
    """LlmMessage → LangChain 消息；纯函数，可单测。"""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    role = m["role"]
    if role == "system":
        return SystemMessage(content=m["content"])
    if role == "user":
        return HumanMessage(content=m["content"])
    if role == "assistant":
        return AIMessage(content=m["content"])
    raise ValueError(
        policy("llm", "client.templates.to_lc_text", str).format(p0=role)
    )  # 静态 Literal 已挡，此为运行期防御


# 内置 provider → OpenAI 兼容 base_url；不在表内者配 llm.base_url 覆盖
_PROVIDER_BASE_URLS = policy("llm", "client._PROVIDER_BASE_URLS", dict[str, str])
_CHAT_OUTPUT_TYPES = policy(
    "llm", "client.chat_output_types", dict[str, frozenset[str]]
)
_REPLY_REQUEST_TIMEOUT_SECONDS = policy(
    "llm", "client.reply_request_timeout_seconds", float,
)
if _REPLY_REQUEST_TIMEOUT_SECONDS <= 0:
    raise PolicyError("llm.client.reply_request_timeout_seconds")


def resolve_base_url(provider: str, base_url: str | None) -> str | None:
    """provider → base_url：显式 base_url 优先，否则查内置映射；无命中 None。纯函数。"""
    if base_url:
        return base_url
    return _PROVIDER_BASE_URLS.get(provider)


def ChatOpenAI(**kwargs: Any) -> BaseChatModel:
    """Construct the real LangChain client only when the first call needs it."""
    from langchain_openai import ChatOpenAI as LangChainChatOpenAI

    return LangChainChatOpenAI(**kwargs)


class InitiationSkipped(Exception):
    """A queued proactive turn lost foreground admission before its SDK call."""


@dataclass
class LlmCallTiming:
    queue_seconds: float = 0.0
    request_seconds: float = 0.0
    request_started: bool = False


class LlmClient:
    """全项目唯一 LLM 出口。持有 LangChain model 与 model 名，负责调用。"""

    def __init__(
        self,
        model: BaseChatModel | None,
        model_name: str,
        model_factory: Callable[[], BaseChatModel] | None = None,
        single_attempt_factory: Callable[[], BaseChatModel] | None = None,
        *,
        single_attempt_model_name: str | None = None,
    ) -> None:
        self._model = model
        self._model_name = model_name
        self._model_factory = model_factory
        self._single_attempt_factory = single_attempt_factory
        self._single_attempt_model_name = single_attempt_model_name or model_name
        self._single_attempt_model: BaseChatModel | None = None
        self._model_lock = threading.Lock()
        self._chat_lock = asyncio.Lock()
        self._background_lock = asyncio.Lock()
        self.can_initiate: Callable[[], bool] = lambda: True
        # 显式传，不依赖 LangChain 的 model_name 属性（fake 未必有）

    @classmethod
    def from_config(cls, config: LlmConfig) -> "LlmClient":
        base_url = resolve_base_url(config.provider, config.base_url)
        if base_url is None:
            raise ConfigError(
                policy("llm", "client.templates.from_config_text", str).format(
                    p0=config.provider, p1=sorted(_PROVIDER_BASE_URLS)
                )
            )
        api_key = os.environ.get(config.api_key_env)
        if not api_key:
            raise ConfigError(
                policy("llm", "client.templates.from_config_text_2", str).format(
                    p0=config.api_key_env
                )
            )

        single_attempt_models = policy(
            "llm", "client.single_attempt_models", dict[str, dict[str, str]],
        )
        single_attempt_model_name = single_attempt_models.get(config.provider, {}).get(
            config.model, config.model,
        )

        def create_model(
            max_retries: int = config.max_retries,
            model_name: str = config.model,
        ) -> BaseChatModel:
            from pydantic import SecretStr

            return ChatOpenAI(
                model=model_name,
                api_key=SecretStr(api_key),
                base_url=base_url,
                timeout=config.timeout,
                max_retries=max_retries,
                temperature=config.temperature,
            )

        return cls(
            None, model_name=config.model, model_factory=create_model,
            single_attempt_factory=lambda: create_model(
                max_retries=0, model_name=single_attempt_model_name,
            ),
            single_attempt_model_name=single_attempt_model_name,
        )

    def _get_model(self) -> BaseChatModel:
        if self._model is not None:
            return self._model

        with self._model_lock:
            if self._model is None:
                if self._model_factory is None:
                    raise RuntimeError(policy("llm", "client.copy.get_model_text", str))
                self._model = self._model_factory()
            return self._model

    def fork(self) -> "LlmClient":
        """Share the lazy SDK model and give this role its own two call slots."""
        return LlmClient(
            self._model, self._model_name, self._get_model,
            self._single_attempt_factory,
            single_attempt_model_name=self._single_attempt_model_name,
        )

    def _get_single_attempt_model(self) -> BaseChatModel:
        with self._model_lock:
            if self._single_attempt_model is None:
                assert self._single_attempt_factory is not None
                self._single_attempt_model = self._single_attempt_factory()
            return self._single_attempt_model

    async def _invoke(
        self,
        messages: list[LlmMessage],
        kwargs: dict[str, Any],
        output_type: str,
        timing: LlmCallTiming | None,
        call_lock: asyncio.Lock,
    ) -> AIMessage:
        proactive = output_type in {
            "initiate_chat", "initiate_chat_match", "reading_followup", "mutter_wander",
            "reading_mutter", "question_knowledge", "question_personal",
            "question_reflective", "quote_question",
        }
        queued_at = time.monotonic()
        try:
            async with call_lock:
                if timing is not None:
                    timing.queue_seconds = time.monotonic() - queued_at
                if proactive and not self.can_initiate():
                    raise InitiationSkipped()
                if timing is not None and self._single_attempt_factory is not None:
                    model = self._single_attempt_model
                    if model is None:
                        model = await asyncio.to_thread(self._get_single_attempt_model)
                else:
                    model = self._model
                    if model is None:
                        model = await asyncio.to_thread(self._get_model)
                if proactive and not self.can_initiate():
                    raise InitiationSkipped()
                started = time.monotonic()
                if timing is not None:
                    timing.request_started = True
                try:
                    return await model.ainvoke(
                        [_to_lc(message) for message in messages], **kwargs
                    )
                finally:
                    if timing is not None:
                        timing.request_seconds = time.monotonic() - started
        finally:
            if (
                timing is not None
                and not timing.request_started
                and not timing.queue_seconds
            ):
                timing.queue_seconds = time.monotonic() - queued_at

    async def complete(
        self,
        messages: list[LlmMessage],
        *,
        module: str,
        output_type: str,
        correlation_id: str,
        json_mode: bool = False,
        tools: list[dict[str, Any]] | None = None,
        single_attempt_timing: LlmCallTiming | None = None,
        background: bool = False,
    ) -> LLMOutput:
        """Use the configured call slot, with an override for deferred chat checks."""
        prompt_messages = [
            LlmMessage(role=message["role"], content=message["content"])
            for message in messages
        ]
        kwargs: dict[str, Any] = {}
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if tools:
            kwargs["tools"] = tools  # OpenAI 兼容 function calling 工具定义
        if module == "expression" and output_type == "reply":
            kwargs["timeout"] = _REPLY_REQUEST_TIMEOUT_SECONDS
        chat_types = _CHAT_OUTPUT_TYPES.get(module)
        chat = not background and chat_types is not None and output_type in chat_types
        response = await self._invoke(
            prompt_messages, kwargs, output_type, single_attempt_timing,
            self._chat_lock if chat else self._background_lock,
        )
        content = response.content
        if not isinstance(content, str):
            raise RuntimeError(
                policy("llm", "client.templates.complete_text", str).format(
                    p0=type(content).__name__
                )
            )
        tool_calls: list[dict[str, Any]] = []
        raw_calls = getattr(response, "tool_calls", None)
        if raw_calls:
            for tc in raw_calls:
                # LangChain 返回 pydantic ToolCall（有 model_dump）；兼容裸 dict。
                if hasattr(tc, "model_dump"):
                    tool_calls.append(cast(dict[str, Any], tc.model_dump()))
                else:
                    tool_calls.append(cast(dict[str, Any], tc))
        prompt_tokens, completion_tokens = _extract_tokens(response)
        return LLMOutput(
            module=module,
            type=output_type,
            model=(
                self._single_attempt_model_name
                if single_attempt_timing is not None and self._single_attempt_factory
                else self._model_name
            ),
            content=content,
            correlation_id=correlation_id,
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            call_id=str(uuid.uuid4()),
            prompt_messages=prompt_messages,
        )
