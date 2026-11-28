"""大模型调用层：OpenAI 兼容协议，支持流式与图片输入。"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from typing import AsyncIterator

from openai import AsyncOpenAI, APIError, APIConnectionError, APITimeoutError, RateLimitError

from config import Config, ModelSpec

Message = dict[str, object]


class LLMError(RuntimeError):
    pass


@dataclass
class ImagePart:
    data: bytes
    mime: str = "image/jpeg"


def _to_data_url(img: ImagePart) -> str:
    b64 = base64.b64encode(img.data).decode("ascii")
    return f"data:{img.mime};base64,{b64}"


class LLMClient:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._clients: dict[tuple[str, str], AsyncOpenAI] = {}

    def _client(self, spec: ModelSpec) -> AsyncOpenAI:
        key = (spec.base_url, spec.api_key)
        client = self._clients.get(key)
        if client is None:
            client = AsyncOpenAI(
                api_key=spec.api_key,
                base_url=spec.base_url,
                timeout=120.0,
                max_retries=2,
            )
            self._clients[key] = client
        return client

    async def close(self) -> None:
        for client in self._clients.values():
            try:
                await client.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()

    def build_messages(
        self,
        history: list[dict[str, str]],
        user_text: str,
        images: list[ImagePart] | None = None,
    ) -> list[Message]:
        messages: list[Message] = [{"role": "system", "content": self.cfg.system_prompt}]
        for item in history:
            messages.append({"role": item["role"], "content": item["content"]})

        if images:
            parts: list[dict[str, object]] = []
            if user_text.strip():
                parts.append({"type": "text", "text": user_text.strip()})
            for img in images:
                parts.append({"type": "image_url", "image_url": {"url": _to_data_url(img)}})
            messages.append({"role": "user", "content": parts})
        else:
            messages.append({"role": "user", "content": user_text.strip()})
        return messages

    async def stream(
        self,
        spec: ModelSpec,
        messages: list[Message],
    ) -> AsyncIterator[str]:
        client = self._client(spec)
        try:
            response = await client.chat.completions.create(
                model=spec.model,
                messages=messages,  # type: ignore[arg-type]
                stream=True,
                temperature=0.7,
            )
        except RateLimitError as exc:
            raise LLMError("上游限流了（429），换个模型或稍后再试") from exc
        except APITimeoutError as exc:
            raise LLMError("上游超时，稍后再试") from exc
        except APIConnectionError as exc:
            raise LLMError(f"连不上模型接口：{exc}") from exc
        except APIError as exc:
            raise LLMError(f"模型接口报错：{exc}") from exc

        try:
            async for chunk in response:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                piece = getattr(delta, "content", None)
                if piece:
                    yield piece
        finally:
            await response.close()

    async def complete(self, spec: ModelSpec, messages: list[Message]) -> str:
        client = self._client(spec)
        try:
            resp = await client.chat.completions.create(
                model=spec.model,
                messages=messages,  # type: ignore[arg-type]
                temperature=0.7,
            )
        except RateLimitError as exc:
            raise LLMError("上游限流了（429），稍后再试") from exc
        except APITimeoutError as exc:
            raise LLMError("上游超时，稍后再试") from exc
        except APIConnectionError as exc:
            raise LLMError(f"连不上模型接口：{exc}") from exc
        except APIError as exc:
            raise LLMError(f"模型接口报错：{exc}") from exc
        choice = resp.choices[0].message.content if resp.choices else ""
        return choice or ""
