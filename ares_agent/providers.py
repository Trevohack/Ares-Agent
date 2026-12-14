"""Asynchronous SSE transports. Only public text and named tool arguments leave this layer."""

from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from .google_provider import (
    GOOGLE_PROTOCOLS,
    GoogleCredentials,
    GoogleSignInRequired,
    endpoint_project,
    validate_model,
)
from .security import digest
from .settings import PRESETS, Connection, Model, text_model

GEMINI_PROTOCOLS = {"gemini", "vertex-gemini"}


def gemini_thinking_levels(model_id: str):
    if model_id in {"gemini-4-hydrogen", "gemini-4-neon"}:
        return ("LOW", "MEDIUM", "HIGH", "XHIGH")
    if model_id in {"gemini-4-carbon", "gemini-4-argon"}:
        return ("LOW", "MEDIUM", "HIGH")
    return ()


def inference_model(connection, model):
    """Expand old registry defaults where a larger turn is supported."""
    if model.output != 4096:
        return model
    if connection.protocol in GEMINI_PROTOCOLS and gemini_thinking_levels(model.id):
        # Stay inside a single GenerateContent segment, including on Carbon.
        window = model.window
        if connection.protocol == "vertex-gemini" and window == 32768:
            window = 1_048_576
        return replace(model, window=window, output=min(32768, window))
    if connection.endpoint == PRESETS["openai"][1] and model.id in {"gpt-5.4", "gpt-5.4-mini"}:
        return replace(model, output=min(32768, model.window))
    if connection.protocol == "codex":
        # Codex receives a requested size in its instructions and owns the actual cap.
        return replace(model, output=min(16384, model.window))
    return model


def supports_images(connection, model):
    return (
        "vision" in model.capabilities
        or connection.protocol == "codex"
        or connection.protocol in GEMINI_PROTOCOLS and model.id.startswith("gemini-")
        or connection.protocol == "messages" and model.id.startswith(("claude-3", "claude-haiku-4", "claude-sonnet-4", "claude-opus-4"))
        or connection.endpoint == PRESETS["openai"][1]
        and model.id.startswith(("gpt-4o", "gpt-4.1", "gpt-5", "gpt-6", "o3", "o4"))
    )


class ProviderError(RuntimeError):
    def __init__(self, message, retryable=False, retry_after=0.0, *, kind=""):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.kind = kind


class ProviderCapacityError(ProviderError):
    """The provider cannot currently accept another turn for this account."""


class ProviderOutputLimit(ProviderCapacityError):
    """The response ran out of output space before producing a complete result."""

    def __init__(self, message="Provider reached its per-response output limit (MAX_TOKENS)."):
        super().__init__(message, True)


class ProviderRouteError(ProviderCapacityError):
    """A route failure that other workers should account for."""

    def __init__(self, message, kind, *, retry_after=0.0, rejected=False):
        scope, cooldown, retryable = {
            "rate_limit": ("provider", 120, True),
            "quota": ("provider", 900, False),
            "auth": ("provider", 300, False),
            "connection": ("provider", 60, True),
            "stall": ("model", 180, True),
            "unavailable": ("model", 300, False),
        }[kind]
        super().__init__(message, retryable, retry_after)
        self.kind = kind
        self.scope = scope
        self.cooldown = max(cooldown, retry_after)
        self.rejected = rejected


class ProviderModelUnavailable(ProviderRouteError):
    """The selected inference model was not found at the approved endpoint."""

    def __init__(self, message):
        super().__init__(message, "unavailable", rejected=True)


@dataclass
class Usage:
    """Provider totals with cache and reasoning counters as subsets."""

    input: int = 0
    output: int = 0
    cached: int = 0
    reasoning: int = 0
    reported: bool = False
    cache_write: int = 0

    def record(
        self,
        inputs: object,
        outputs: object,
        *,
        cached: object = 0,
        cache_write: object = 0,
        reasoning: object = 0,
    ) -> None:
        input_total, output_total = token_count(inputs), token_count(outputs)
        if input_total is None or output_total is None:
            return
        read = token_count(cached) or 0
        write = token_count(cache_write) or 0
        if read + write > input_total:
            read = write = 0
        thought = token_count(reasoning) or 0
        self.input, self.output = input_total, output_total
        self.cached, self.cache_write = read, write
        self.reasoning = thought if thought <= output_total else 0
        self.reported = True


def token_count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def status_error(response, kind=""):
    if response.is_success:
        return
    code = response.status_code
    try:
        wait = float(response.headers.get("retry-after", "0"))
        wait = max(0.0, wait) if math.isfinite(wait) else 0.0
    except ValueError:
        try:
            date = parsedate_to_datetime(response.headers.get("retry-after", ""))
            wait = max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            wait = 0.0
    detail = {
        401: "Check the saved API key.",
        403: "The key or account lacks access.",
        404: "The model or endpoint is unavailable.",
        429: "Provider rate or quota limit.",
    }.get(code, "")
    quota = kind in {"insufficient_quota", "insufficient_balance"}
    if quota:
        detail = "The provider reports insufficient quota or balance."
    message = f"Provider returned HTTP {code}" + (f". {detail}" if detail else "")
    if kind in {"content_filter", "safety", "policy_violation"}:
        raise ProviderError(message, kind="policy")
    if quota or code == 429:
        raise ProviderRouteError(
            message, "quota" if quota else "rate_limit", retry_after=wait, rejected=True,
        )
    if code in {401, 403}:
        raise ProviderRouteError(message, "auth", rejected=True)
    if kind in {"context_length_exceeded", "context_window_exceeded"}:
        raise ProviderError(message, True, kind="context")
    if code == 404:
        raise ProviderModelUnavailable(message)
    if code in {408, 500, 502, 503, 504}:
        raise ProviderRouteError(message, "connection", retry_after=wait)
    raise ProviderError(message)


async def stream_status(response):
    if response.is_success:
        return
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=4096):
        body.extend(chunk)
        if len(body) >= 8192:
            break
    try:
        data = json.loads(body)
        failure = data.get("error") if isinstance(data, dict) else None
        kind = failure.get("code") or failure.get("type") if isinstance(failure, dict) else ""
    except (ValueError, RecursionError):
        kind = ""
    status_error(response, kind if isinstance(kind, str) else "")


class ModelCatalog(list):
    """Keep the name/window pair API while retaining advertised output ceilings."""

    def __init__(self):
        super().__init__()
        self.output_limits: dict[str, int] = {}

    def output_limit(self, name, window, fallback=2048):
        return min(self.output_limits.get(name, min(fallback, window // 4)), window)


class Transport:
    def __init__(self, client=None):
        self.client = client
        self.google = GoogleCredentials()

    def session(self):
        return httpx.AsyncClient(
            timeout=httpx.Timeout(45, connect=10), follow_redirects=False, trust_env=False
        )

    @staticmethod
    def headers(c):
        if not c.approved:
            raise ValueError(f"Data sharing is disabled for {c.name}")
        if c.protocol == "codex":
            raise ValueError("Codex authentication is managed by the Codex CLI")
        if c.protocol in GOOGLE_PROTOCOLS:
            raise ValueError("Vertex AI authentication is managed by Google Cloud CLI")
        key = c.credential()
        if c.protocol == "messages":
            return {"anthropic-version": "2023-06-01", "x-api-key": key}
        if c.protocol == "gemini":
            return {"x-goog-api-key": key}
        return {"Authorization": f"Bearer {key}"} if key else {}

    async def discover(self, c: Connection):
        if c.protocol in GOOGLE_PROTOCOLS:
            raise ValueError("Register Vertex AI model IDs with ares setup google --model.")
        if c.protocol == "codex":
            from .codex_provider import SIGN_IN, account_catalog

            if not c.approved:
                raise ValueError(f"Data sharing is disabled for {c.name}")
            signed_in, models = await account_catalog()
            if not signed_in:
                raise ValueError(SIGN_IN)
            return [(m.get("model") or m["id"], None) for m in models]
        headers = self.headers(c)
        async with self.session() if self.client is None else Borrow(self.client) as client:
            url = c.endpoint + "/models"
            params: dict[str, str] = {}
            records = ModelCatalog()
            for _ in range(100):
                response = await client.get(url, headers=headers, params=params)
                status_error(response)
                raw = response.json()
                items = raw.get("models", []) if c.protocol == "gemini" else raw.get("data", [])
                for item in items:
                    name = str(item.get("id") or item.get("name", "")).removeprefix("models/")
                    if c.protocol == "gemini" and (
                        not text_model(name, c.protocol)
                        or (
                            "supportedGenerationMethods" in item
                            and "generateContent" not in item["supportedGenerationMethods"]
                        )
                    ):
                        continue
                    if name:
                        records.append(
                            (name, item.get("inputTokenLimit") or item.get("context_length"))
                        )
                        output_limit = item.get("outputTokenLimit")
                        if type(output_limit) is int and 256 <= output_limit <= 10_000_000:
                            records.output_limits[name] = output_limit
                if c.protocol == "gemini" and raw.get("nextPageToken"):
                    params = {"pageToken": raw["nextPageToken"]}
                elif c.protocol == "messages" and raw.get("has_more") and raw.get("last_id"):
                    params = {"after_id": raw["last_id"]}
                else:
                    break
            return records

    @staticmethod
    def request(
        c, m, system, content, limit, structured, effort, tool, *,
        savings_profile="standard", images=(), schema=None,
    ):
        native_efforts = gemini_thinking_levels(m.id) if c.protocol in GEMINI_PROTOCOLS else ()
        if effort and effort not in m.efforts and effort.upper() not in native_efforts:
            raise ValueError("Reasoning effort is absent from the model registry")
        if tool and "tools" not in m.capabilities:
            raise ValueError("Tool calling is absent from the model registry")
        attachments = [base64.b64encode(data).decode("ascii") for data in images]
        if c.protocol == "messages":
            body = {
                "model": m.id,
                "system": system,
                "max_tokens": limit,
                "stream": True,
                "messages": [{"role": "user", "content": content}],
            }
            if "cache" in m.capabilities:
                body["system"] = [
                    {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
                ]
            if attachments:
                body["messages"][0]["content"] = [
                    {"type": "text", "text": content},
                    *({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}
                      for data in attachments),
                ]
            if tool:
                body.update(
                    tools=[
                        {
                            "name": tool["name"],
                            "description": tool["description"],
                            "input_schema": tool["parameters"],
                        }
                    ],
                    tool_choice={"type": "tool", "name": tool["name"]},
                )
            if effort:
                body["output_config"] = {"effort": effort}
            return "/messages", body
        if c.protocol in GEMINI_PROTOCOLS:
            gen = {"maxOutputTokens": limit}
            if structured and not tool and ("json" in m.capabilities or m.id.startswith("gemini-")):
                gen["responseMimeType"] = "application/json"
                if schema:
                    gen["responseJsonSchema"] = schema
            if effort:
                gen["thinkingConfig"] = {"thinkingLevel": effort.upper()}
            body = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": content}]}],
                "generationConfig": gen,
            }
            if m.id.startswith("gemma-"):
                body.pop("systemInstruction")
                body["contents"][0]["parts"][0]["text"] = system + "\n\n" + content
            body["contents"][0]["parts"].extend(
                {"inlineData": {"mimeType": "image/jpeg", "data": data}} for data in attachments
            )
            if tool:
                body.update(
                    tools=[{"functionDeclarations": [tool]}],
                    toolConfig={
                        "functionCallingConfig": {
                            "mode": "ANY",
                            "allowedFunctionNames": [tool["name"]],
                        }
                    },
                )
            return "/models/" + quote(m.id, safe="") + ":streamGenerateContent?alt=sse", body
        body = {
            "model": m.id,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "stream": True,
            m.output_parameter: limit,
        }
        native_cache = savings_profile == "full" and c.endpoint == PRESETS["openai"][1]
        if attachments:
            body["messages"][1]["content"] = [
                {"type": "text", "text": content},
                *({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}}
                  for data in attachments),
            ]
        if "stream_usage" in m.capabilities or native_cache:
            body["stream_options"] = {"include_usage": True}
        if effort:
            body["reasoning_effort"] = effort
        if structured and "json" in m.capabilities:
            body["response_format"] = {"type": "json_object"}
        if tool:
            body.update(
                tools=[{"type": "function", "function": tool}],
                tool_choice={"type": "function", "function": {"name": tool["name"]}},
            )
        if native_cache and (system or tool):
            # Affinity metadata only. Prompt caching still requires an exact
            # provider prefix match, and small requests may register no hit.
            prefix = [m.id, system, body.get("tools"), body.get("response_format")]
            stamp = json.dumps(prefix, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            body["prompt_cache_key"] = "ares-v1-" + digest(stamp.encode())[:32]
        return "/chat/completions", body

    async def generate(
        self,
        c: Connection,
        m: Model,
        system,
        content,
        usage: Usage,
        *,
        structured=False,
        effort="",
        tool=None,
        schema=None,
        savings_profile="standard",
        images=(),
    ):
        if not c.approved:
            raise ValueError(f"Data sharing is disabled for {c.name}")
        if c.protocol == "codex":
            if tool is not None:
                raise ValueError(
                    "Codex connections accept structured replies with an output schema"
                )
            from .codex_provider import generate

            async for text in generate(
                m,
                system,
                content,
                usage,
                effort=effort,
                schema=schema,
                savings_profile=savings_profile,
                images=images,
            ):
                yield text
            return
        base_url = c.endpoint
        if c.protocol in GOOGLE_PROTOCOLS:
            project = endpoint_project(base_url, c.protocol)
            validate_model(m.id, c.protocol)
            try:
                token = await self.google.token()
            except GoogleSignInRequired as exc:
                raise ProviderRouteError(str(exc), "auth", rejected=True) from None
            headers = {
                "Authorization": f"Bearer {token}",
                "x-goog-user-project": project,
            }
        else:
            try:
                headers = self.headers(c)
            except ValueError as exc:
                raise ProviderRouteError(str(exc), "auth", rejected=True) from None
        path, body = self.request(
            c,
            m,
            system,
            content,
            m.output,
            structured,
            effort,
            tool,
            savings_profile=savings_profile,
            images=images,
            schema=schema,
        )
        terminal = False
        done = False
        output_limited = False
        size = 0
        tool_started = False
        try:
            async with self.session() if self.client is None else Borrow(self.client) as client:
                # A larger reasoning allowance can delay the first streamed text.
                timeout = httpx.Timeout(min(180, 45 + max(0, m.output - 4096) / 256), connect=10)
                async with client.stream(
                    "POST", base_url + path, headers=headers, json=body, timeout=timeout,
                ) as response:
                    if c.protocol in GEMINI_PROTOCOLS | GOOGLE_PROTOCOLS and response.status_code == 404:
                        raise ProviderModelUnavailable(
                            f"{m.ref} is unavailable at the configured Google endpoint. "
                            "Check the model ID, project and region."
                        )
                    if c.protocol in GOOGLE_PROTOCOLS and response.status_code == 401:
                        self.google.invalidate()
                        raise ProviderRouteError(
                            "Vertex AI rejected the Google session. Run ares setup google to check sign-in.",
                            "auth", rejected=True,
                        )
                    if c.protocol in GOOGLE_PROTOCOLS and response.status_code == 403:
                        raise ProviderRouteError(
                            "Vertex AI denied access. Check the project, billing, API enablement, and IAM permissions.",
                            "auth", rejected=True,
                        )
                    await stream_status(response)
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].lstrip()
                        if raw == "[DONE]":
                            done = True
                            break
                        data = json.loads(raw)
                        if "error" in data:
                            error = data["error"]
                            category = str(error.get("type", error.get("code", ""))) if isinstance(error, dict) else ""
                            if category in {"content_filter", "safety", "policy_violation"}:
                                raise ProviderError("Provider refused this request.", kind="policy")
                            raise ProviderError("Provider reported a stream error", True, kind="stream")
                        chunks = []
                        if c.protocol in {"chat", "vertex-chat"}:
                            u = data.get("usage") or {}
                            if u:
                                details = u.get("prompt_tokens_details") or {}
                                usage.record(
                                    u.get("prompt_tokens"),
                                    u.get("completion_tokens"),
                                    cached=details.get("cached_tokens"),
                                    cache_write=details.get("cache_write_tokens"),
                                    reasoning=(u.get("completion_tokens_details") or {}).get(
                                        "reasoning_tokens"
                                    ),
                                )
                            for choice in data.get("choices", [])[:1]:
                                delta = choice.get("delta", {})
                                if not tool:
                                    chunks.append(delta.get("content") or "")
                                for call in delta.get("tool_calls", []):
                                    fn = call.get("function", {})
                                    if (
                                        not tool
                                        or call.get("index", 0) != 0
                                        or fn.get("name", tool["name"]) != tool["name"]
                                    ):
                                        raise ProviderError("Unexpected tool call")
                                    if fn.get("name"):
                                        tool_started = True
                                    if fn.get("arguments") and not tool_started:
                                        raise ProviderError(
                                            "Tool arguments arrived before the tool was identified"
                                        )
                                    chunks.append(fn.get("arguments", ""))
                                finish = choice.get("finish_reason")
                                if finish == "length":
                                    output_limited = True
                                if finish == "content_filter":
                                    raise ProviderError(f"Generation stopped: {finish}", kind="policy")
                                terminal = terminal or bool(finish)
                        elif c.protocol == "messages":
                            kind = data.get("type")
                            u = data.get("usage") or data.get("message", {}).get("usage") or {}
                            if (fresh := token_count(u.get("input_tokens"))) is not None:
                                read = token_count(u.get("cache_read_input_tokens", usage.cached))
                                write = token_count(
                                    u.get("cache_creation_input_tokens", usage.cache_write)
                                )
                                if read is not None and write is not None:
                                    usage.record(
                                        fresh + read + write,
                                        u.get("output_tokens", usage.output),
                                        cached=read,
                                        cache_write=write,
                                    )
                            elif (
                                usage.reported
                                and (out := token_count(u.get("output_tokens"))) is not None
                            ):
                                usage.output = out
                            delta = data.get("delta", {})
                            if (
                                kind == "content_block_start"
                                and data.get("content_block", {}).get("type") == "tool_use"
                            ):
                                if not tool or data["content_block"]["name"] != tool["name"]:
                                    raise ProviderError("Unexpected tool call")
                                tool_started = True
                            if not tool and delta.get("type") == "text_delta":
                                chunks.append(delta["text"])
                            if tool_started and delta.get("type") == "input_json_delta":
                                chunks.append(delta["partial_json"])
                            if delta.get("stop_reason") == "max_tokens":
                                output_limited = True
                            terminal = terminal or kind == "message_stop"
                        else:
                            u = data.get("usageMetadata") or {}
                            if (out := token_count(u.get("candidatesTokenCount", 0))) is not None:
                                thought = token_count(u.get("thoughtsTokenCount")) or 0
                                usage.record(
                                    u.get("promptTokenCount"),
                                    out + thought,
                                    cached=u.get("cachedContentTokenCount"),
                                    reasoning=thought,
                                )
                            for candidate in data.get("candidates", [])[:1]:
                                for part in candidate.get("content", {}).get("parts", []):
                                    if part.get("thought"):
                                        continue
                                    if not tool:
                                        chunks.append(part.get("text", ""))
                                    if "functionCall" in part:
                                        fc = part["functionCall"]
                                        if not tool or fc.get("name") != tool["name"]:
                                            raise ProviderError("Unexpected tool call")
                                        tool_started = True
                                        chunks.append(json.dumps(fc.get("args", {})))
                                finish = candidate.get("finishReason")
                                if finish == "MAX_TOKENS":
                                    output_limited = True
                                elif finish and finish != "STOP":
                                    raise ProviderError(f"Generation stopped: {finish}", kind="policy")
                                terminal = terminal or finish == "STOP"
                        for chunk in chunks:
                            size += len(chunk)
                            if size > 1_000_000:
                                raise ProviderError("Response exceeds local size limit")
                            if chunk:
                                yield chunk
            if output_limited:
                raise ProviderOutputLimit()
            if not (terminal or done):
                raise ProviderError("Stream ended before a completion marker", True, kind="stream")
            if tool and not tool_started:
                raise ProviderError("Provider completed without calling the requested tool", True, kind="capability")
        except httpx.TransportError as exc:
            if output_limited:
                raise ProviderOutputLimit() from None
            raise ProviderRouteError(
                f"Provider connection failed ({type(exc).__name__})",
                "stall" if isinstance(exc, httpx.ReadTimeout) else "connection",
            ) from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ProviderError(f"Invalid provider stream ({type(exc).__name__})", True, kind="malformed") from None


class Borrow:
    """Injected HTTP client remains owned by the caller."""

    def __init__(self, client):
        self.client = client

    async def __aenter__(self):
        return self.client

    async def __aexit__(self, *args):
        return False
