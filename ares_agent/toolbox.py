"""User-invoked tools use a closed typed registry. Extensions are explicitly configured."""

import asyncio
import json
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .apps import Apps
from .changes import Changes
from .context import inventory
from .efficiency import evidence_block
from .learning import Learning
from .security import clean, read_text
from .verification import process, sandbox

TOOL_CAPTURE_LIMIT = 128_000


@dataclass(frozen=True)
class Tool:
    arguments: dict
    permission: str
    timeout: int
    handler: str


TOOLS = {
    "files.read": Tool({"path": str}, "read", 10, "read"),
    "team.message": Tool({"target": str, "topic": str, "message": str, "paths": list}, "read", 10, "team_message"),
    "code.search": Tool({"query": str}, "read", 20, "search"),
    "git.diff": Tool({}, "read", 10, "diff"),
    "git.status": Tool({}, "read", 10, "status"),
    "worktree.list": Tool({}, "read", 10, "trees"),
    "worktree.create": Tool({"name": str}, "write", 30, "tree_create"),
    "files.apply": Tool({}, "write", 30, "apply"),
    "files.undo": Tool({"path": str}, "write", 30, "undo"),
    "tests.run": Tool({}, "sandbox", 75, "test"),
    "shell.run": Tool({"argv": list}, "sandbox", 75, "shell"),
    "process.start": Tool({"argv": list}, "sandbox", 15, "process_start"),
    "process.poll": Tool({"handle": str}, "read", 5, "process_poll"),
    "process.exec": Tool({"handle": str, "argv": list}, "sandbox", 45, "process_exec"),
    "process.stop": Tool({"handle": str}, "sandbox", 15, "process_stop"),
    "docs.fetch": Tool({"url": str}, "network", 20, "fetch"),
    "data.json": Tool({"text": str}, "read", 3, "parse"),
    "evidence.block": Tool({"name": str, "handle": str}, "read", 3, "block"),
    "block.run": Tool({"id": str}, "sandbox", 75, "run_block"),
    "memory.read": Tool({}, "read", 10, "memory"),
    "plugin.run": Tool({"name": str, "input": str}, "sandbox", 75, "plugin"),
    "mcp.call": Tool({"server": str, "name": str, "arguments": dict}, "external", 45, "mcp"),
    "app.read": Tool({"app": str, "action": str, "target": str}, "app data", 45, "app_read"),
}


class Toolbox:
    def __init__(self, store, cfg, pid, root, processes=None):
        self.store, self.cfg, self.pid, self.root = store, cfg, pid, root
        self.processes = processes

    @staticmethod
    def validate_call(name, args):
        if name not in TOOLS:
            raise ValueError("Unknown tool")
        t = TOOLS[name]
        if (
            not isinstance(args, dict)
            or set(args) != set(t.arguments)
            or any(type(args[k]) is not typ for k, typ in t.arguments.items())
        ):
            raise ValueError(f"Expected arguments: {', '.join(t.arguments)}")
        return t

    async def run(self, name, args, approved=False, *, limit=16000):
        t = self.validate_call(name, args)
        if t.permission != "read" and not approved:
            raise ValueError(f"Confirm the {t.permission} operation with /approve")
        self.store.mutate(self.pid, "tool.started", "USER", name, export=False)
        outcome = "tool.failed"
        try:
            async with asyncio.timeout(t.timeout):
                value = await getattr(self, t.handler)(**args)
            body = clean(str(value))
            if len(body) > limit:
                body = body[:limit] + f"\n[Capture limit reached at {limit:,} characters]"
            outcome = "tool.completed"
            return {"tool": name, "result": body}
        except asyncio.CancelledError:
            outcome = "tool.cancelled"
            raise
        finally:
            self.store.mutate(self.pid, outcome, "USER", name, export=False)

    async def read(self, path):
        return (await asyncio.to_thread(read_text, self.root, path))[0]

    async def team_message(self, **kwargs):
        raise ValueError("team.message is an internal agent handoff; use /prompt to revise the user's brief")

    async def managed_process(self, operation, **args):
        if self.processes is None:
            raise ValueError("Process tools need an active model mission to own their lifetime; ask the builder to run this tool")
        result = await getattr(self.processes, operation)(**args)
        return result if isinstance(result, str) else json.dumps(result)

    async def process_start(self, argv):
        return await self.managed_process("start", argv=argv)

    async def process_poll(self, handle):
        return await self.managed_process("poll", handle=handle)

    async def process_exec(self, handle, argv):
        return await self.managed_process("execute", handle=handle, argv=argv)

    async def process_stop(self, handle):
        return await self.managed_process("stop", handle=handle)

    async def search(self, query):
        if not query:
            raise ValueError("Provide a search term")

        def execute():
            out = []
            for path in inventory(self.root):
                try:
                    body, _ = read_text(self.root, path)
                except (ValueError, OSError):
                    continue
                for i, line in enumerate(body.splitlines(), 1):
                    if query.lower() in line.lower():
                        out.append(f"{path}:{i}: {line[:240]}")
                    if len(out) >= 60:
                        return "\n".join(out)
            return "\n".join(out)

        return await asyncio.to_thread(execute)

    async def git(self, *args):
        # No external diff drivers, credential helpers, hooks or pagers are needed.
        code, out = await process(
            [
                "git",
                "--no-pager",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            self.root,
        )
        if code:
            raise ValueError(out[-1000:])
        return out

    async def diff(self):
        return await self.git("diff", "--no-ext-diff", "--no-textconv", "--stat")

    async def status(self):
        return await self.git("status", "--short")

    async def trees(self):
        return await self.git("worktree", "list", "--porcelain")

    async def tree_create(self, name):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
            raise ValueError("Invalid worktree name")
        dest = self.store.directory(self.pid) / "worktrees" / name
        dest.parent.mkdir(exist_ok=True)
        if dest.exists():
            raise ValueError("Worktree already exists")
        return await self.git("worktree", "add", "--detach", str(dest), "HEAD")

    async def apply(self):
        return await asyncio.to_thread(Changes(self.store).transfer, self.pid, "apply")

    async def undo(self, path):
        return await asyncio.to_thread(Changes(self.store).transfer, self.pid, "undo", path or None)

    async def test(self):
        return await self.shell(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"])

    async def shell(self, argv):
        if not argv or not all(isinstance(a, str) and len(a) < 4096 for a in argv):
            raise ValueError("Provide an argv array")
        state, _, _ = self.store.get(self.pid)
        code, out = await sandbox(self.root, state["changes"], self.cfg.sandbox_image, argv)
        if code == 0:
            proposal = await asyncio.to_thread(Learning(self.store).observe, self.root, argv)
            if proposal:
                out = f"Reusable Block proposal {proposal}. Use /blocks to review.\n" + out
        return f"Exit {code}\n{out}"

    async def run_block(self, id):
        argv = await asyncio.to_thread(Learning(self.store).block, self.root, id)
        return await self.shell(argv)

    async def fetch(self, url):
        u = urlsplit(url)
        if (
            u.scheme != "https"
            or u.hostname not in self.cfg.research_hosts
            or u.username
            or u.password
            or u.port not in {None, 443}
        ):
            raise ValueError("Research host has not been approved in runtime.json")
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=12) as client:
            async with client.stream("GET", url) as res:
                res.raise_for_status()
                out = bytearray()
                async for chunk in res.aiter_bytes(4096):
                    out.extend(chunk)
                    if len(out) > TOOL_CAPTURE_LIMIT:
                        break
        body = out[:TOOL_CAPTURE_LIMIT].decode(errors="replace")
        if len(out) > TOOL_CAPTURE_LIMIT:
            body += f"\n[Download limit reached at {TOOL_CAPTURE_LIMIT:,} bytes]"
        return body

    async def parse(self, text):
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False)

    async def block(self, name, handle):
        body = await asyncio.to_thread(self.store.recall_tool_result, self.pid, handle)
        return evidence_block(name, body)

    async def memory(self):
        return (self.store.directory(self.pid) / "uptonow.md").read_text(encoding="utf-8")

    async def plugin(self, name, input):
        if name not in self.cfg.plugins:
            raise ValueError("Unknown configured plugin")
        return await self.shell([*self.cfg.plugins[name], input])

    async def app_read(self, app, action, target):
        return await Apps(self.store).run(app, action, target)

    async def mcp(self, server, name, arguments):
        from contextlib import AsyncExitStack

        if server not in self.cfg.mcp_servers:
            raise ValueError("Unknown configured MCP server")
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            raise ValueError("Install the mcp extra to enable stdio servers") from None
        command, *argv = self.cfg.mcp_servers[server]
        params = StdioServerParameters(
            command=command,
            args=argv,
            cwd=str(self.root),
            env={
                k: v
                for k, v in os.environ.items()
                if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP"}
            },
        )
        async with AsyncExitStack() as stack:
            errors = stack.enter_context(open(os.devnull, "w"))
            r, w = await stack.enter_async_context(stdio_client(params, errlog=errors))
            session = await stack.enter_async_context(ClientSession(r, w))
            await session.initialize()
            result = await session.call_tool(name, arguments)
            if result.isError:
                raise ValueError("MCP tool failed: " + clean("\n".join(c.text for c in result.content if c.type == "text"))[:2000])
            return "\n".join(c.text for c in result.content if c.type == "text")
