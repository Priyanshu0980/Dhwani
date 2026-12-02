"""Abstracted async LLM client supporting Groq and Google Gemini."""

from __future__ import annotations

import asyncio
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Literal, Sequence

logger = logging.getLogger("dhwani.llm")


class LLMError(RuntimeError):
    """Base error raised for LLM provider failures."""


class LLMConfigError(LLMError):
    """Raised when LLM provider configuration or API keys are invalid."""


class LLMTimeoutError(LLMError):
    """Raised when an LLM request exceeds the configured timeout."""


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """Normalized message entry for conversational memory."""

    role: Literal["user", "assistant"]
    content: str


class LLMClient(ABC):
    """Provider-agnostic interface for chat completion."""

    provider_name: str
    model_name: str

    @abstractmethod
    async def generate(
        self,
        system_prompt: str,
        messages: Sequence[ChatMessage],
        max_tokens: int = 350,
    ) -> str:
        """Generate a single conversational reply."""


class GroqLLMClient(LLMClient):
    """Groq API implementation using AsyncGroq."""

    provider_name = "groq"

    def __init__(
        self,
        api_key: str,
        model: str = "llama-3.3-70b-versatile",
        timeout_seconds: float = 20.0,
    ) -> None:
        if not api_key:
            raise LLMConfigError("GROQ_API_KEY is missing.")
        try:
            from groq import AsyncGroq
        except ImportError as exc:
            raise LLMConfigError(
                "The 'groq' package is not installed. Run pip install -r requirements.txt."
            ) from exc

        self.model_name = model
        self.timeout_seconds = timeout_seconds
        self._client = AsyncGroq(api_key=api_key, timeout=timeout_seconds)

    async def generate(
        self,
        system_prompt: str,
        messages: Sequence[ChatMessage],
        max_tokens: int = 350,
    ) -> str:
        payload: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            text = msg.content.strip()
            if text:
                payload.append({"role": msg.role, "content": text})

        try:
            completion = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self.model_name,
                    messages=payload,  # type: ignore[arg-type]
                    max_tokens=max_tokens,
                    temperature=0.75,
                ),
                timeout=self.timeout_seconds + 2.0,
            )
        except asyncio.TimeoutError as exc:
            logger.exception("Groq API request timed out (model=%s).", self.model_name)
            raise LLMTimeoutError("Groq API request timed out.") from exc
        except Exception as exc:
            logger.exception("Groq API request failed (model=%s).", self.model_name)
            if "timeout" in str(exc).lower():
                raise LLMTimeoutError("Groq API request timed out.") from exc
            raise LLMError(f"Groq API error: {exc}") from exc

        choices = getattr(completion, "choices", None) or []
        if not choices or not choices[0].message or not choices[0].message.content:
            logger.error("Groq returned an empty completion object: %r", completion)
            raise LLMError("Groq returned an empty response.")
        return choices[0].message.content.strip()


class GeminiLLMClient(LLMClient):
    """Google Gemini API implementation using the google-genai SDK."""

    provider_name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-2.5-flash",
        timeout_seconds: float = 20.0,
    ) -> None:
        if not api_key:
            raise LLMConfigError("GEMINI_API_KEY is missing.")
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise LLMConfigError(
                "The 'google-genai' package is not installed. Run pip install -r requirements.txt."
            ) from exc

        self.model_name = model
        self.timeout_seconds = timeout_seconds
        self._types = types
        self._client = genai.Client(api_key=api_key)

    @staticmethod
    def _extract_response_text(response: Any) -> str | None:
        try:
            text = getattr(response, "text", None)
            if text and text.strip():
                return text.strip()
        except Exception:
            pass

        candidates = getattr(response, "candidates", None) or []
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            parts = getattr(content, "parts", None) or []
            collected = [
                getattr(part, "text", "")
                for part in parts
                if getattr(part, "text", None) and not getattr(part, "thought", False)
            ]
            joined = "".join(collected).strip()
            if joined:
                return joined
        return None

    async def generate(
        self,
        system_prompt: str,
        messages: Sequence[ChatMessage],
        max_tokens: int = 350,
    ) -> str:
        # Merge consecutive same-role messages so Gemini turn alternation stays valid.
        merged_turns: list[tuple[str, list[str]]] = []
        for msg in messages:
            clean = msg.content.strip()
            if not clean:
                continue
            gemini_role = "model" if msg.role == "assistant" else "user"
            if merged_turns and merged_turns[-1][0] == gemini_role:
                merged_turns[-1][1].append(clean)
            else:
                merged_turns.append((gemini_role, [clean]))

        if not merged_turns:
            merged_turns = [("user", ["Hey!"])]

        contents = [
            self._types.Content(
                role=role,
                parts=[self._types.Part.from_text(text="\n".join(parts))],
            )
            for role, parts in merged_turns
        ]

        config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "max_output_tokens": max_tokens,
            "temperature": 0.75,
        }
        # Disable hidden thinking burn on Gemini 2.5 Flash so short replies never return empty.
        if (
            "2.5" in self.model_name
            and hasattr(self._types, "ThinkingConfig")
        ):
            config_kwargs["thinking_config"] = self._types.ThinkingConfig(
                thinking_budget=0
            )

        config = self._types.GenerateContentConfig(**config_kwargs)

        try:
            response = await asyncio.wait_for(
                self._client.aio.models.generate_content(
                    model=self.model_name,
                    contents=contents,
                    config=config,
                ),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            logger.exception("Gemini API request timed out (model=%s).", self.model_name)
            raise LLMTimeoutError("Gemini API request timed out.") from exc
        except Exception as exc:
            logger.exception("Gemini API request failed (model=%s).", self.model_name)
            if "timeout" in str(exc).lower():
                raise LLMTimeoutError("Gemini API request timed out.") from exc
            raise LLMError(f"Gemini API error: {exc}") from exc

        extracted = self._extract_response_text(response)
        if not extracted:
            logger.error("Gemini returned an empty response: %r", response)
            raise LLMError("Gemini returned an empty response.")
        return extracted


def create_llm_client_from_env() -> LLMClient:
    """Instantiate the configured LLM provider from environment variables."""
    provider = os.getenv("LLM_PROVIDER", "groq").strip().lower()
    raw_timeout = os.getenv("LLM_TIMEOUT_SECONDS", "20").strip()
    try:
        timeout_seconds = max(5.0, float(raw_timeout))
    except ValueError:
        logger.warning(
            "Invalid LLM_TIMEOUT_SECONDS '%s'; defaulting to 20s.", raw_timeout
        )
        timeout_seconds = 20.0

    if provider == "groq":
        api_key = os.getenv("GROQ_API_KEY", "").strip()
        model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
        return GroqLLMClient(
            api_key=api_key,
            model=model or "llama-3.3-70b-versatile",
            timeout_seconds=timeout_seconds,
        )

    if provider == "gemini":
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
        return GeminiLLMClient(
            api_key=api_key,
            model=model or "gemini-2.5-flash",
            timeout_seconds=timeout_seconds,
        )

    raise LLMConfigError(
        f"Unsupported LLM_PROVIDER '{provider}'. Expected 'groq' or 'gemini'."
    )
