import base64
import json
from dataclasses import dataclass
from urllib.parse import quote

import httpx


@dataclass(frozen=True)
class Media:
    data: bytes
    mime: str
    filename: str


@dataclass(frozen=True)
class Reply:
    text: str
    units: int | None
    truncated: bool = False


class ProviderError(Exception):
    def __init__(self, kind: str, headers=None):
        self.kind = kind
        self.headers = headers or {}
        super().__init__(kind)


class Adapter:
    def __init__(self, name, url, key, client: httpx.AsyncClient, account=""):
        self.name = name
        self.url = url.rstrip("/")
        self.key = key
        self.client = client
        self.account = account

    async def request(self, mode, model, messages, schema, media, timeout, max_output):
        headers = {"Authorization": f"Bearer {self.key}"}
        extra = {}
        if self.name == "gemini":
            headers = {"x-goog-api-key": self.key}
            url = f"{self.url}/models/{quote(model, safe='')}:generateContent"
            data = self.gemini_payload(messages, schema, media, max_output)
        elif self.name == "cloudflare":
            url = f"{self.url}/accounts/{self.account}/ai/run/{quote(model, safe='/@')}"
            data = {"messages": messages, "max_tokens": max_output}
            if schema and model.endswith("70b-instruct-fp8-fast"):
                data["response_format"] = {"type": "json_schema", "json_schema": schema.model_json_schema()}
        elif mode == "audio":
            url = f"{self.url}/audio/transcriptions"
            data = None
            extra = {
                "data": {"model": model, "response_format": "json"},
                "files": {"file": (media.filename, media.data, media.mime)},
            }
        else:
            url = f"{self.url}/chat/completions"
            if mode == "vision":
                messages = [*messages[:-1], {"role": "user", "content": [
                    {"type": "text", "text": messages[-1]["content"]},
                    {"type": "image_url", "image_url": {"url": f"data:{media.mime};base64,{b64(media)}"}},
                ]}]
            data = {"model": model, "messages": messages, "max_tokens": max_output}
            if schema:
                data["response_format"] = {"type": "json_object"}
            if self.name == "groq" and model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
                data["reasoning_effort"] = "low"
                if schema:
                    data["response_format"] = {"type": "json_schema", "json_schema": {
                        "name": schema.__name__, "strict": True, "schema": schema.model_json_schema(),
                    }}
            if self.name == "openrouter":
                data["provider"] = {"max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0},
                                    "allow_fallbacks": False}
        try:
            response = await self.client.post(url, headers=headers, json=data, timeout=timeout, **extra)
        except httpx.RequestError as exc:
            raise ProviderError("temporary") from exc
        status = response.status_code
        if status == 429:
            raise ProviderError("quota", response.headers)
        if status >= 500 or status == 408:
            raise ProviderError("temporary")
        if status >= 400:
            try:
                body = response.json()
                error = body.get("error", {}) if isinstance(body, dict) else {}
                if not isinstance(error, dict):
                    error = {}
                code = str(error.get("code", "")).lower()
                message = str(error.get("message", "")).lower()
                metadata = error.get("metadata") or {}
                moderation = isinstance(metadata, dict) and metadata.get("reasons") and status in {400, 403}
                if (code in {"content_policy_violation", "safety", "content_filter", "moderation"}
                        or "content policy violation" in message or "flagged for moderation" in message or moderation):
                    raise ProviderError("safety")
                if self.name == "gemini":
                    if ("location is not supported" in message or "not available in your country" in message
                            or "not available in your region" in message):
                        raise ProviderError("region")
                    if "api key not valid" in message:
                        raise ProviderError("disabled")
                    if status == 404:
                        raise ProviderError("model")
                    if status in {402, 403}:
                        raise ProviderError("access")
            except ValueError:
                pass
            if status in {401, 402, 403}:
                raise ProviderError("disabled")
            if schema and status in {400, 422}:
                raise ProviderError("format")
            raise ProviderError("input")
        try:
            return self.decode(response.json(), mode)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            raise ProviderError("temporary") from exc

    def decode(self, payload, mode):
        if self.name == "gemini":
            if payload.get("promptFeedback", {}).get("blockReason"):
                raise ProviderError("safety")
            candidate = payload["candidates"][0]
            if candidate.get("finishReason") in {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}:
                raise ProviderError("safety")
            if candidate.get("finishReason") == "MAX_TOKENS":
                return Reply("", payload.get("usageMetadata", {}).get("totalTokenCount"), truncated=True)
            parts = candidate["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
            return Reply(text, payload.get("usageMetadata", {}).get("totalTokenCount"))
        if self.name == "cloudflare":
            result = payload["result"]
            if result.get("finish_reason") in {"safety", "content_filter"}:
                raise ProviderError("safety")
            if result.get("finish_reason") in {"length", "max_tokens"}:
                return Reply("", (result.get("usage") or {}).get("total_tokens"), truncated=True)
            value = result["response"]
            return Reply(json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value,
                         (result.get("usage") or {}).get("total_tokens"))
        if mode == "audio":
            return Reply(payload["text"], None)
        choice = payload["choices"][0]
        if choice.get("finish_reason") in {"content_filter", "safety"} or choice["message"].get("refusal"):
            raise ProviderError("safety")
        if choice.get("finish_reason") == "length":
            return Reply("", (payload.get("usage") or {}).get("total_tokens"), truncated=True)
        return Reply(choice["message"]["content"], (payload.get("usage") or {}).get("total_tokens"))

    @staticmethod
    def gemini_payload(messages, schema, media, max_output):
        user_parts = [{"text": msg["content"]} for msg in messages if msg["role"] != "system"]
        if media:
            user_parts.append({"inlineData": {"mimeType": media.mime, "data": b64(media)}})
        config = {"maxOutputTokens": max_output}
        if schema:
            config["responseMimeType"] = "application/json"
        return {
            "systemInstruction": {"parts": [{"text": msg["content"]} for msg in messages if msg["role"] == "system"]},
            "contents": [{"role": "user", "parts": user_parts}],
            "generationConfig": config,
        }


def b64(media: Media) -> str:
    return base64.b64encode(media.data).decode("ascii")
