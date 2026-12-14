"""Bridge to the official Codex CLI. Authentication stays in Codex."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from . import __version__
from .providers import (
    ProviderCapacityError,
    ProviderError,
    ProviderModelUnavailable,
    ProviderOutputLimit,
    ProviderRouteError,
    Usage,
)

LIMIT = 1_048_576
SIGN_IN = "A ChatGPT session is required. Run ares setup codex to connect one."
CATALOG_TIMEOUT = 20
TURN_IDLE_TIMEOUT = 180
TURN_TIMEOUT = 420


class CodexSignInRequired(ValueError):
    """Ares has no signed-in ChatGPT session to reuse."""


EXEC_FLAGS = (
    "--ignore-user-config",
    "--ignore-rules",
    "--ephemeral",
    "--skip-git-repo-check",
    "--sandbox",
    "read-only",
    "--json",
    "--color",
    "never",
)
CODEX_OPTIONS = {
    "model_provider": "openai",
    "forced_login_method": "chatgpt",
}
EXEC_OPTIONS = {
    "approval_policy": "never",
    "web_search": "disabled",
    "project_doc_max_bytes": 0,
    "features.shell_tool": False,
    "features.hooks": False,
    "features.plugins": False,
    "features.remote_plugin": False,
    "features.apps": False,
    "features.browser_use": False,
    "features.computer_use": False,
    "features.multi_agent": False,
    "features.multi_agent_v2": False,
    "features.view_image": False,
    "features.memories": False,
    "features.skip_host_skill_discovery": True,
    "features.skill_search": False,
}
ENV_NAMES = {
    "APPDATA",
    "CODEX_HOME",
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "LOCALAPPDATA",
    "LOGNAME",
    "PATH",
    "PATHEXT",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USER",
    "USERNAME",
    "USERPROFILE",
    "WINDIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
}


def command() -> list[str]:
    override = os.getenv("ARES_CODEX_BIN")
    if override:
        path = Path(override)
        if (
            not path.is_absolute()
            or not path.is_file()
            or path.suffix.lower() in {".cmd", ".bat", ".ps1"}
        ):
            raise ValueError("ARES_CODEX_BIN must point to an absolute Codex executable path")
        return [str(path)]
    paths = [Path(part) for part in os.get_exec_path() if Path(part).is_absolute()]
    if os.name != "nt":
        found = shutil.which("codex", path=os.pathsep.join(map(str, paths))) if paths else None
        if found:
            return [found]
    else:
        # Use the npm pack's native executable so cancellation owns the actual process.
        architecture = {"AMD64": ("x64", "x86_64"), "ARM64": ("arm64", "aarch64")}.get(
            platform.machine().upper()
        )
        for directory in paths:
            executable = directory / "codex.exe"
            if executable.is_file():
                return [str(executable)]
            if not architecture or not (directory / "codex.cmd").is_file():
                continue
            package_arch, target_arch = architecture
            npm_scope = directory / "node_modules" / "@openai"
            target = Path("vendor") / f"{target_arch}-pc-windows-msvc" / "bin" / "codex.exe"
            native = next(
                (
                    candidate
                    for base in (npm_scope / "codex" / "node_modules" / "@openai", npm_scope)
                    if (candidate := base / f"codex-win32-{package_arch}" / target).is_file()
                ),
                None,
            )
            if native:
                return [str(native)]
    raise ValueError("Install the official Codex CLI on PATH, or set ARES_CODEX_BIN")


def environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name.upper() in ENV_NAMES}


def options(values: dict[str, Any]) -> list[str]:
    return [
        argument
        for key, value in values.items()
        for argument in ("-c", f"{key}={json.dumps(value)}")
    ]


@asynccontextmanager
async def child(args: list[str], cwd: str) -> AsyncIterator[asyncio.subprocess.Process]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *command(),
            *args,
            cwd=cwd,
            env=environment(),
            limit=LIMIT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError:
        raise ProviderError("Could not start the Codex CLI") from None

    async def finish():
        if proc.stdin:
            proc.stdin.close()
        stdout = proc.stdout
        assert stdout is not None

        async def reap():
            while await stdout.read(16384):
                pass
            await proc.wait()
            if proc.stdin:
                with suppress(BrokenPipeError, ConnectionResetError):
                    await proc.stdin.wait_closed()

        try:
            async with asyncio.timeout(0.5):
                await reap()
        except TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            # A launcher or descendant can keep the pipe open after the CLI exits.
            # Do not let cleanup swallow a retry or block an explicit pause.
            with suppress(TimeoutError):
                async with asyncio.timeout(2):
                    await reap()

    try:
        yield proc
    finally:
        cleanup = asyncio.create_task(finish())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise


async def read_message(proc: asyncio.subprocess.Process) -> dict[str, Any]:
    assert proc.stdout is not None
    try:
        line = await proc.stdout.readline()
        if not line:
            raise ProviderError("Codex closed its response stream")
        message = json.loads(line)
        if isinstance(message, dict):
            return message
    except (UnicodeError, ValueError):
        pass
    raise ProviderError("Codex returned an invalid or oversized event")


class Catalog:
    """Use App Server for account and model metadata, independently of inference."""

    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc
        self.sequence = 0

    async def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(message).encode() + b"\n")
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise ProviderError("Codex closed its request stream") from None

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.sequence += 1
        try:
            async with asyncio.timeout(CATALOG_TIMEOUT):
                await self.send({"method": method, "params": params, "id": self.sequence})
                while True:
                    message = await read_message(self.proc)
                    if message.get("id") == self.sequence and "method" not in message:
                        result = message.get("result")
                        if isinstance(result, dict):
                            return result
                        if method == "account/read":
                            error = message.get("error")
                            code = error.get("code") if isinstance(error, dict) else None
                            if code not in (-32601, -32602):
                                outcome = failure(error)
                                if isinstance(outcome, ProviderCapacityError) or str(outcome) == SIGN_IN:
                                    raise outcome
                                raise ProviderCapacityError(
                                    "The Codex account check is temporarily unavailable. Resume when it responds.",
                                    retryable=True,
                                )
                        raise ProviderError(
                            f"Codex could not complete {method}. Check your Codex CLI version and login."
                        )
                    if "id" in message and "method" in message:
                        await self.send(
                            {
                                "id": message["id"],
                                "error": {"code": -32601, "message": "Request unsupported by Ares"},
                            }
                        )
        except TimeoutError:
            raise ProviderCapacityError(
                f"Codex account bridge did not finish {method} in {CATALOG_TIMEOUT:g} seconds.",
                retryable=True,
            ) from None


async def account_catalog(*, include_models: bool = True) -> tuple[bool, list[dict[str, Any]]]:
    try:
        return await _read_catalog(include_models)
    except ProviderCapacityError as exc:
        if not exc.retryable:
            raise
        await asyncio.sleep(min(exc.retry_after or .3, 3))
        return await _read_catalog(include_models)


async def _read_catalog(include_models: bool) -> tuple[bool, list[dict[str, Any]]]:
    with tempfile.TemporaryDirectory(prefix="ares-codex-") as cwd:
        async with child(
            ["app-server", "--listen", "stdio://", *options(CODEX_OPTIONS)], cwd
        ) as proc:
            rpc = Catalog(proc)
            await rpc.request(
                "initialize", {"clientInfo": {"name": "ares-agent", "version": __version__}}
            )
            await rpc.send({"method": "initialized"})
            data = await rpc.request("account/read", {"refreshToken": False})
            account = data.get("account") or {}
            signed_in = account.get("type") == "chatgpt"
            if not signed_in or not include_models:
                return signed_in, []
            models: list[dict[str, Any]] = []
            cursor = None
            for _ in range(10):
                params = {"includeHidden": False, "limit": 50, "modelProvider": "openai"}
                if cursor:
                    params["cursor"] = cursor
                result = await rpc.request("model/list", params)
                models.extend(result.get("data", []))
                cursor = result.get("nextCursor")
                if not cursor:
                    return True, models
            raise ProviderError("Codex returned too many model catalog pages")


async def login(*, device: bool = False) -> None:
    args = ["login", *options(CODEX_OPTIONS)]
    if device:
        args.append("--device-auth")
    with tempfile.TemporaryDirectory(prefix="ares-codex-login-") as cwd:
        proc = await asyncio.create_subprocess_exec(*command(), *args, env=environment(), cwd=cwd)
        try:
            async with asyncio.timeout(600):
                if await proc.wait():
                    raise ValueError("Codex sign-in did not complete")
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                await proc.wait()


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if "anyOf" in schema:
        return {**schema, "anyOf": [strict_schema(branch) for branch in schema["anyOf"]]}
    if schema.get("type") == "object":
        props = {key: strict_schema(value) for key, value in schema["properties"].items()}
        return {
            **schema,
            "properties": props,
            "required": list(props),
            "additionalProperties": False,
        }
    if schema.get("type") == "array":
        return {**schema, "items": strict_schema(schema["items"])}
    return schema


def update_usage(value: object, usage: Usage) -> None:
    if not isinstance(value, dict):
        return
    usage.record(
        value.get("input_tokens"),
        value.get("output_tokens"),
        cached=value.get("cached_input_tokens"),
        reasoning=value.get("reasoning_output_tokens"),
    )


def failure(message: object) -> ProviderError:
    # Never quote Codex diagnostics, which can contain configuration or account data.
    text = str(message).lower()
    if any(mark in text for mark in ("content_filter", "policy_violation", "safety refusal")):
        return ProviderError("Codex refused this request under its content policy.", kind="policy")
    if any(mark in text for mark in ("context_length_exceeded", "context window exceeded")):
        return ProviderError("Codex context window exceeded.", True, kind="context")
    if any(mark in text for mark in ("max_output_tokens", "output limit reached", "max output tokens")):
        return ProviderOutputLimit()
    if any(mark in text for mark in ("usage limit", "usage_limit", "quota")):
        return ProviderRouteError(
            "Codex account usage or rate limit reached. Resume after account capacity is available.",
            "quota",
        )
    if any(mark in text for mark in ("rate limit", "rate_limit", "too many requests", "429")):
        return ProviderRouteError(
            "Codex temporarily rate-limited this request.", "rate_limit", retry_after=3,
        )
    if any(mark in text for mark in ("unauthorized", "logged out", "login", "sign in", "401")):
        return ProviderRouteError(SIGN_IN, "auth")
    if any(
        mark in text for mark in ("model is not supported", "model not found", "does not exist")
    ):
        return ProviderModelUnavailable(
            "The Codex account cannot use this model. Run ares setup codex to refresh."
        )
    return ProviderError(
        "Codex could not complete the turn. Check connection and run ares codex status."
    )


async def read_turn_event(
    proc: asyncio.subprocess.Process, idle_deadline: float, turn_deadline: float
) -> dict[str, Any]:
    deadline = min(idle_deadline, turn_deadline)
    try:
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        async with asyncio.timeout_at(deadline):
            return await read_message(proc)
    except TimeoutError:
        message = (
            f"Codex stopped reporting turn progress for {TURN_IDLE_TIMEOUT:g} seconds."
            if idle_deadline < turn_deadline
            else f"Codex did not finish the turn within {TURN_TIMEOUT:g} seconds."
        )
        raise ProviderRouteError(message, "stall") from None


async def generate(
    model,
    system: str,
    content: str,
    usage: Usage,
    *,
    effort: str = "",
    schema: dict[str, Any] | None = None,
    savings_profile: str = "standard",
    images=(),
) -> AsyncIterator[str]:
    if effort and effort not in model.efforts:
        raise ValueError("Reasoning effort is absent from the Codex model registry")
    signed_in, _ = await account_catalog(include_models=False)
    if not signed_in:
        raise ProviderRouteError(SIGN_IN, "auth", rejected=True)
    overrides = {**CODEX_OPTIONS, **EXEC_OPTIONS}
    if effort:
        overrides["model_reasoning_effort"] = effort
    with tempfile.TemporaryDirectory(prefix="ares-codex-turn-") as cwd:
        instructions = Path(cwd) / "instructions.md"
        proposal_mode = "files" in (schema or {}).get("properties", {})
        delivery = (
            "Deliver the requested file paths and contents through your final JSON response. "
            "Ares is the workspace writer. Your temporary read-only process can submit this JSON."
            if proposal_mode
            else "Reply directly from the supplied context."
        )
        bridge = (
            f"{delivery} Use the supplied context and send any question or tool "
            "request in your final reply for Ares to handle. Avoid native tools, including "
            f"apply_patch and shell commands. Keep the response within {model.output} tokens."
        )
        if savings_profile == "full":
            delivery = (
                "Submit files in final JSON. Ares writes them."
                if proposal_mode
                else "Answer directly."
            )
            bridge = (
                f"{delivery} Use supplied context. Return questions or tool requests to Ares in the final reply. "
                f"Use no native tools. Limit {model.output} tokens."
            )
        instructions.write_text(f"{system}\n{bridge}\n", encoding="utf-8")
        overrides["model_instructions_file"] = instructions.as_posix()
        args = ["exec", *EXEC_FLAGS, *options(overrides), "--model", model.id]
        for i, image in enumerate(images, 1):
            attachment = Path(cwd) / f"reference-{i}.jpg"
            attachment.write_bytes(image)
            args.append(f"--image={attachment}")
        if schema is not None:
            path = Path(cwd) / "output-schema.json"
            path.write_text(json.dumps(strict_schema(schema)), encoding="utf-8")
            args.extend(("--output-schema", str(path)))
        # The CLI loads transient role instructions and reads user context from stdin.
        prompt = content
        async with child([*args, "-"], cwd) as proc:
            assert proc.stdin is not None
            clock = asyncio.get_running_loop().time
            started = clock()
            idle_deadline = started + TURN_IDLE_TIMEOUT
            turn_deadline = started + TURN_TIMEOUT
            try:
                async with asyncio.timeout_at(min(idle_deadline, turn_deadline)):
                    proc.stdin.write(prompt.encode())
                    await proc.stdin.drain()
            except TimeoutError:
                raise ProviderCapacityError(
                    "Codex did not accept the turn input in time.", retryable=True
                ) from None
            except (BrokenPipeError, ConnectionResetError):
                raise ProviderError(
                    "Codex closed its input. Check the Codex CLI version and login."
                ) from None
            finally:
                proc.stdin.close()
            last_message = ""
            last_error: object = None
            attempted_tool = False
            while True:
                event = await read_turn_event(proc, idle_deadline, turn_deadline)
                kind = event.get("type")
                if kind in {"turn.started", "item.started", "item.updated", "item.completed"}:
                    idle_deadline = clock() + TURN_IDLE_TIMEOUT
                if kind == "error":
                    last_error = event.get("message")
                if kind in {"item.started", "item.completed"}:
                    item = event.get("item") or {}
                    if item.get("type") in {
                        "command_execution",
                        "mcp_tool_call",
                        "web_search",
                        "collab_agent_tool_call",
                        "file_change",
                    }:
                        attempted_tool = True
                    if kind == "item.completed" and item.get("type") == "agent_message":
                        last_message = item.get("text", "")
                if kind == "turn.failed":
                    error = failure(event.get("error") or last_error)
                    if attempted_tool and str(error).startswith("Codex could not complete"):
                        raise ProviderError(
                            "Codex left a tool request without a final reply. Use /retry to request a proposal through Ares.",
                            retryable=True,
                        )
                    raise error
                if kind == "turn.completed":
                    update_usage(event.get("usage"), usage)
                    if not last_message or not isinstance(last_message, str):
                        raise ProviderError(
                            "Codex left a tool request without a final reply. Use /retry to request a proposal through Ares."
                            if attempted_tool
                            else "Codex returned no final message",
                            retryable=attempted_tool,
                        )
                    yield last_message
                    return
