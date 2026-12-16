"""Auto-switching Gemini + OpenAI-compatible AI ModelRouter with safety catch and tool calling."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import aiohttp

try:
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types as genai_types
except ImportError:  # pragma: no cover
    genai = None  # type: ignore[assignment]
    genai_errors = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]

logger = logging.getLogger("dhwani.ai_router")

PRIMARY_CHAT_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
)
FAST_BACKGROUND_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
)

DEFAULT_COOLDOWN_SECONDS = 60.0
NOT_FOUND_COOLDOWN_SECONDS = 300.0
DEFAULT_REQUEST_TIMEOUT_SECONDS = 25.0


@dataclass(frozen=True, slots=True)
class RouterMessage:
    """Normalized turn passed to ModelRouter."""

    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Provider-agnostic function/tool declaration."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(slots=True)
class RouterResponse:
    """Structured response returned by ModelRouter (never throws on safety blocks)."""

    text: str
    model_used: str = ""
    blocked_by_safety: bool = False
    block_reason: str | None = None
    tool_calls_executed: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class ModelRouter:
    """Resilient async LLM router with per-model cooldowns, safety capture, and cross-provider fallback."""

    def __init__(
        self,
        *,
        gemini_api_key: str | None = None,
        groq_api_key: str | None = None,
        openrouter_api_key: str | None = None,
        timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    ) -> None:
        self.gemini_api_key = (
            gemini_api_key
            if gemini_api_key is not None
            else (
                os.getenv("GEMINI_API_KEY", "").strip()
                or os.getenv("GOOGLE_API_KEY", "").strip()
            )
        )
        self.groq_api_key = (
            groq_api_key if groq_api_key is not None else os.getenv("GROQ_API_KEY", "").strip()
        )
        self.openrouter_api_key = (
            openrouter_api_key
            if openrouter_api_key is not None
            else os.getenv("OPENROUTER_API_KEY", "").strip()
        )
        self.groq_model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"
        self.openrouter_model = os.getenv("OPENROUTER_MODEL", "google/gemini-2.0-flash-001").strip() or "google/gemini-2.0-flash-001"
        self.timeout_seconds = timeout_seconds
        self.cooldown_seconds = cooldown_seconds
        self.cooldown_until: dict[str, float] = {}

        self._client: Any | None = None
        if self.gemini_api_key and genai is not None:
            self._client = genai.Client(api_key=self.gemini_api_key)

    @property
    def is_configured(self) -> bool:
        return bool(self._client is not None or self.groq_api_key or self.openrouter_api_key)

    def _is_on_cooldown(self, model: str, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        return self.cooldown_until.get(model, 0.0) > ts

    def _mark_cooldown(self, model: str, seconds: float | None = None) -> None:
        dur = self.cooldown_seconds if seconds is None else seconds
        self.cooldown_until[model] = time.time() + dur

    @staticmethod
    def _classify_exception(exc: BaseException) -> tuple[bool, bool, str]:
        """Return (is_retryable_cooldown, is_not_found, short_reason)."""
        status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        msg = str(exc)
        low = msg.lower()

        if isinstance(exc, asyncio.TimeoutError) or "timeout" in low or "timed out" in low:
            return True, False, "timeout"
        if status_code == 429 or "429" in low or "resourceexhausted" in low or "resource_exhausted" in low or "quota" in low or "rate limit" in low:
            return True, False, "429/rate-limited"
        if status_code in (500, 502, 503, 504) or "503" in low or "unavailable" in low or "overload" in low:
            return True, False, f"{status_code or 503}/overloaded"
        if status_code == 404 or "404" in low or "not_found" in low or "not found" in low:
            return True, True, "404/unavailable"
        return True, False, type(exc).__name__

    @staticmethod
    def _build_safety_settings() -> list[Any]:
        if genai_types is None:
            return []
        off_thresh = getattr(
            genai_types.HarmBlockThreshold,
            "OFF",
            genai_types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
        )
        high_thresh = genai_types.HarmBlockThreshold.BLOCK_ONLY_HIGH
        return [
            genai_types.SafetySetting(
                category=genai_types.HarmCategory.HARM_CATEGORY_HARASSMENT,
                threshold=off_thresh,
            ),
            genai_types.SafetySetting(
                category=genai_types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                threshold=high_thresh,
            ),
            genai_types.SafetySetting(
                category=genai_types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                threshold=high_thresh,
            ),
            genai_types.SafetySetting(
                category=genai_types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                threshold=high_thresh,
            ),
        ]

    @staticmethod
    def _build_gemini_tools(tools: Sequence[ToolDefinition] | None) -> list[Any] | None:
        if not tools or genai_types is None:
            return None
        declarations = [
            genai_types.FunctionDeclaration(
                name=t.name,
                description=t.description,
                parameters=t.parameters,
            )
            for t in tools
        ]
        return [genai_types.Tool(function_declarations=declarations)]

    @staticmethod
    def _build_gemini_contents(messages: Sequence[RouterMessage]) -> list[Any]:
        assert genai_types is not None
        merged: list[tuple[str, list[str]]] = []
        for m in messages:
            clean = m.content.strip()
            if not clean:
                continue
            role = "model" if m.role == "assistant" else "user"
            if merged and merged[-1][0] == role:
                merged[-1][1].append(clean)
            else:
                merged.append((role, [clean]))
        if not merged:
            merged = [("user", ["Hey!"])]
        return [
            genai_types.Content(
                role=role,
                parts=[genai_types.Part.from_text(text="\n".join(parts))],
            )
            for role, parts in merged
        ]

    @staticmethod
    def _check_safety_block(response: Any) -> str | None:
        prompt_fb = getattr(response, "prompt_feedback", None)
        block_reason = getattr(prompt_fb, "block_reason", None)
        if block_reason and "UNSPECIFIED" not in str(block_reason).upper():
            return str(block_reason)

        candidates = getattr(response, "candidates", None) or []
        for cand in candidates:
            finish = getattr(cand, "finish_reason", None)
            if finish:
                finish_upper = str(finish).upper()
                if any(
                    tok in finish_upper
                    for tok in ("SAFETY", "PROHIBITED", "BLOCKLIST", "SPII", "RECITATION")
                ):
                    return str(finish)
        return None

    @staticmethod
    def _extract_gemini_text(response: Any) -> str:
        try:
            direct = getattr(response, "text", None)
            if isinstance(direct, str) and direct.strip():
                return direct.strip()
        except Exception:
            pass
        candidates = getattr(response, "candidates", None) or []
        for cand in candidates:
            content = getattr(cand, "content", None)
            parts = getattr(content, "parts", None) or []
            texts = [
                getattr(p, "text", "")
                for p in parts
                if getattr(p, "text", None) and not getattr(p, "thought", False)
            ]
            joined = "".join(texts).strip()
            if joined:
                return joined
        return ""

    @staticmethod
    def _tool_fallback_text(executed_tools: Sequence[dict[str, Any]]) -> str:
        for item in reversed(executed_tools):
            res = item.get("result")
            if isinstance(res, dict):
                msg = str(res.get("message") or res.get("error") or "").strip()
                if msg:
                    return msg
        return "done!"

    async def _call_gemini_model(
        self,
        model: str,
        *,
        system_prompt: str,
        messages: Sequence[RouterMessage],
        max_tokens: int,
        temperature: float,
        tools: Sequence[ToolDefinition] | None,
        tool_executor: ToolExecutor | None,
    ) -> RouterResponse:
        assert self._client is not None and genai_types is not None

        contents = self._build_gemini_contents(messages)
        gemini_tools = self._build_gemini_tools(tools)
        safety_settings = self._build_safety_settings()
        executed_tools: list[dict[str, Any]] = []

        base_config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "max_output_tokens": max_tokens,
            "temperature": temperature,
            "safety_settings": safety_settings,
        }
        no_tools_config = genai_types.GenerateContentConfig(**base_config_kwargs)
        config = (
            genai_types.GenerateContentConfig(**base_config_kwargs, tools=gemini_tools)
            if gemini_tools
            else no_tools_config
        )

        max_tool_rounds = 2
        for _round in range(max_tool_rounds + 1):
            active_config = config if _round < max_tool_rounds else no_tools_config
            response = await asyncio.wait_for(
                self._client.aio.models.generate_content(
                    model=model,
                    contents=contents,
                    config=active_config,
                ),
                timeout=self.timeout_seconds,
            )

            block_reason = self._check_safety_block(response)
            if block_reason is not None:
                return RouterResponse(
                    text="",
                    model_used=model,
                    blocked_by_safety=True,
                    block_reason=block_reason,
                    tool_calls_executed=executed_tools,
                )

            fn_calls = getattr(response, "function_calls", None) or []
            if fn_calls and tool_executor is not None and _round < max_tool_rounds:
                candidates = getattr(response, "candidates", None) or []
                if candidates and getattr(candidates[0], "content", None) is not None:
                    contents.append(candidates[0].content)
                else:
                    contents.append(
                        genai_types.Content(
                            role="model",
                            parts=[
                                genai_types.Part.from_function_call(
                                    name=fc.name, args=dict(fc.args or {})
                                )
                                for fc in fn_calls
                            ],
                        )
                    )

                response_parts: list[Any] = []
                for fc in fn_calls:
                    args = dict(fc.args or {})
                    try:
                        result = await tool_executor(fc.name, args)
                    except Exception as exc:
                        logger.exception("AI tool '%s' raised an error.", fc.name)
                        result = {
                            "ok": False,
                            "error": str(exc),
                            "message": f"couldn't run {fc.name} right now, try again in a bit.",
                        }
                    executed_tools.append({"name": fc.name, "args": args, "result": result})
                    response_parts.append(
                        genai_types.Part.from_function_response(
                            name=fc.name, response=result
                        )
                    )
                contents.append(genai_types.Content(role="user", parts=response_parts))
                continue

            text = self._extract_gemini_text(response)
            if not text:
                if executed_tools:
                    logger.warning(
                        "Gemini model %s returned empty text after tool call; using tool message fallback.",
                        model,
                    )
                    return RouterResponse(
                        text=self._tool_fallback_text(executed_tools),
                        model_used=model,
                        blocked_by_safety=False,
                        tool_calls_executed=executed_tools,
                    )
                return RouterResponse(
                    text="",
                    model_used=model,
                    blocked_by_safety=True,
                    block_reason="EMPTY_RESPONSE",
                    tool_calls_executed=executed_tools,
                )
            return RouterResponse(
                text=text,
                model_used=model,
                blocked_by_safety=False,
                tool_calls_executed=executed_tools,
            )

        return RouterResponse(
            text=self._tool_fallback_text(executed_tools),
            model_used=model,
            tool_calls_executed=executed_tools,
        )

    async def _call_openai_compat(
        self,
        *,
        provider_label: str,
        endpoint: str,
        api_key: str,
        model: str,
        system_prompt: str,
        messages: Sequence[RouterMessage],
        max_tokens: int,
        temperature: float,
        tools: Sequence[ToolDefinition] | None,
        tool_executor: ToolExecutor | None,
    ) -> RouterResponse:
        oai_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for m in messages:
            clean = m.content.strip()
            if clean:
                oai_messages.append({"role": m.role, "content": clean})

        oai_tools = (
            [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
            if tools
            else None
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        executed_tools: list[dict[str, Any]] = []
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)

        max_tool_rounds = 2
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for _round in range(max_tool_rounds + 1):
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": oai_messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                }
                if oai_tools and _round < max_tool_rounds:
                    payload["tools"] = oai_tools

                async with session.post(endpoint, headers=headers, json=payload) as resp:
                    if resp.status in (429, 500, 502, 503, 504):
                        raise RuntimeError(f"{provider_label} HTTP {resp.status}")
                    if resp.status != 200:
                        body = await resp.text()
                        raise RuntimeError(f"{provider_label} HTTP {resp.status}: {body[:200]}")
                    data = await resp.json()

                choices = data.get("choices") or []
                if not choices:
                    raise RuntimeError(f"{provider_label} returned empty choices")
                msg_obj = choices[0].get("message") or {}
                t_calls = msg_obj.get("tool_calls") or []

                if t_calls and tool_executor is not None and _round < max_tool_rounds:
                    oai_messages.append(msg_obj)
                    for tc in t_calls:
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name", ""))
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                        except (ValueError, TypeError):
                            args = {}
                        try:
                            result = await tool_executor(fn_name, args)
                        except Exception as exc:
                            logger.exception("AI tool '%s' raised an error.", fn_name)
                            result = {
                                "ok": False,
                                "error": str(exc),
                                "message": f"couldn't run {fn_name} right now, try again in a bit.",
                            }
                        executed_tools.append({"name": fn_name, "args": args, "result": result})
                        oai_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(tc.get("id", fn_name)),
                                "content": json.dumps(result),
                            }
                        )
                    continue

                content_text = str(msg_obj.get("content") or "").strip()
                if not content_text:
                    if executed_tools:
                        logger.warning(
                            "%s model %s returned empty text after tool call; using tool message fallback.",
                            provider_label,
                            model,
                        )
                        return RouterResponse(
                            text=self._tool_fallback_text(executed_tools),
                            model_used=f"{provider_label}:{model}",
                            blocked_by_safety=False,
                            tool_calls_executed=executed_tools,
                        )
                    return RouterResponse(
                        text="",
                        model_used=f"{provider_label}:{model}",
                        blocked_by_safety=True,
                        block_reason="EMPTY_RESPONSE",
                        tool_calls_executed=executed_tools,
                    )
                return RouterResponse(
                    text=content_text,
                    model_used=f"{provider_label}:{model}",
                    tool_calls_executed=executed_tools,
                )

        return RouterResponse(
            text=self._tool_fallback_text(executed_tools),
            model_used=f"{provider_label}:{model}",
            tool_calls_executed=executed_tools,
        )

    async def _generate_from_chain(
        self,
        chain: tuple[str, ...],
        *,
        system_prompt: str,
        messages: Sequence[RouterMessage],
        max_tokens: int,
        temperature: float,
        tools: Sequence[ToolDefinition] | None,
        tool_executor: ToolExecutor | None,
        allow_fallback_provider: bool = True,
    ) -> RouterResponse:
        now = time.time()
        active_candidates = [m for m in chain if not self._is_on_cooldown(m, now)]
        if not active_candidates:
            # If every model is in cooldown, try the one whose cooldown expires earliest.
            active_candidates = sorted(chain, key=lambda m: self.cooldown_until.get(m, 0.0))

        last_err = ""
        if self._client is not None:
            for model in active_candidates:
                try:
                    return await self._call_gemini_model(
                        model,
                        system_prompt=system_prompt,
                        messages=messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        tools=tools,
                        tool_executor=tool_executor,
                    )
                except Exception as exc:
                    retryable, is_404, short_reason = self._classify_exception(exc)
                    last_err = short_reason
                    cd = NOT_FOUND_COOLDOWN_SECONDS if is_404 else self.cooldown_seconds
                    self._mark_cooldown(model, cd)
                    logger.warning(
                        "AI router switch: model '%s' failed (%s), cooling %ds and trying next.",
                        model,
                        short_reason,
                        int(cd),
                    )
                    if not retryable:
                        break

        if allow_fallback_provider:
            if self.groq_api_key:
                try:
                    logger.warning("AI router falling back to Groq (%s).", self.groq_model)
                    return await self._call_openai_compat(
                        provider_label="groq",
                        endpoint="https://api.groq.com/openai/v1/chat/completions",
                        api_key=self.groq_api_key,
                        model=self.groq_model,
                        system_prompt=system_prompt,
                        messages=messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        tools=tools,
                        tool_executor=tool_executor,
                    )
                except Exception as exc:
                    last_err = str(exc)
                    logger.warning("Groq fallback failed: %s", exc)

            if self.openrouter_api_key:
                try:
                    logger.warning(
                        "AI router falling back to OpenRouter (%s).", self.openrouter_model
                    )
                    return await self._call_openai_compat(
                        provider_label="openrouter",
                        endpoint="https://openrouter.ai/api/v1/chat/completions",
                        api_key=self.openrouter_api_key,
                        model=self.openrouter_model,
                        system_prompt=system_prompt,
                        messages=messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        tools=tools,
                        tool_executor=tool_executor,
                    )
                except Exception as exc:
                    last_err = str(exc)
                    logger.warning("OpenRouter fallback failed: %s", exc)

        return RouterResponse(
            text="",
            model_used="none",
            blocked_by_safety=False,
            error=last_err or "All AI providers failed or are not configured.",
        )

    async def generate_chat(
        self,
        *,
        system_prompt: str,
        messages: Sequence[RouterMessage],
        max_tokens: int = 280,
        temperature: float = 0.78,
        tools: Sequence[ToolDefinition] | None = None,
        tool_executor: ToolExecutor | None = None,
    ) -> RouterResponse:
        """Run the primary conversational + tool-calling model chain."""
        return await self._generate_from_chain(
            PRIMARY_CHAT_MODELS,
            system_prompt=system_prompt,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=tools,
            tool_executor=tool_executor,
            allow_fallback_provider=True,
        )

    async def generate_fast(
        self,
        *,
        system_prompt: str,
        messages: Sequence[RouterMessage],
        max_tokens: int = 120,
        temperature: float = 0.3,
    ) -> RouterResponse:
        """Run the fast background model chain for memory extraction and proactive gating."""
        return await self._generate_from_chain(
            FAST_BACKGROUND_MODELS,
            system_prompt=system_prompt,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=None,
            tool_executor=None,
            allow_fallback_provider=True,
        )
