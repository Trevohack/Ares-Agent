"""Deterministic local parsing and optional resource-limited container tests."""

import ast
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

from .context import inventory
from .security import clean, read_text


class _PageChecks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.findings = []
        self.document_line = None
        self.viewport = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        line, _ = self.getpos()
        if tag == "img" and attributes.get("alt") is None:
            self.findings.append((line, "Image needs alt text or alt=\"\" if decorative"))
        if tag == "html":
            self.document_line = line
            if not (attributes.get("lang") or "").strip():
                self.findings.append((line, "HTML document needs a lang attribute"))
        if tag == "meta" and (attributes.get("name") or "").casefold() == "viewport":
            self.viewport = bool((attributes.get("content") or "").strip()) or self.viewport

    @classmethod
    def parse(cls, body):
        page = cls()
        page.feed(body)
        page.close()
        if page.document_line and not page.viewport:
            page.findings.append((page.document_line, "HTML document needs a viewport meta tag"))
        return page.findings


def check_design_html(changes):
    """Check new HTML defects without requiring repairs to existing markup."""
    findings, checked = [], 0
    for path, change in changes.items():
        if not path.lower().endswith((".html", ".htm")) or change["after"] is None:
            continue
        checked += 1
        existing = Counter(message for _, message in _PageChecks.parse(change["before"] or ""))
        for line, message in _PageChecks.parse(change["after"]):
            if existing[message]:
                existing[message] -= 1
            else:
                findings.append(f"{path}:{line} {message}.")
    if findings:
        return False, findings[:12]
    return True, [f"Design Studio HTML checks passed for {checked} staged file(s)."] if checked else []


PLUGIN_CHECKS = {"html-accessibility": check_design_html}

_JSON_STRING = r'"(?:\\.|[^"\\])*"'
_JSON_COMMENTS = re.compile(_JSON_STRING + r"|//[^\r\n]*|/\*[\s\S]*?\*/")
_JSON_TRAILING_COMMAS = re.compile(_JSON_STRING + r"|,(?=\s*[}\]])")


def parse_json_file(path, body):
    """TypeScript configuration supports comments and trailing commas inside JSON."""
    if re.fullmatch(r"(?:js|ts)config(?:\.[^/]+)?\.json", Path(path).name):
        body = body.removeprefix("\ufeff")
        body = _JSON_COMMENTS.sub(
            lambda m: re.sub(r"[^\r\n]", " ", m[0]) if m[0].startswith("/") else m[0], body
        )
        body = _JSON_TRAILING_COMMAS.sub(lambda m: " " if m[0] == "," else m[0], body)
    return json.loads(body)


def check_python_imports(trees):
    """Check explicit imports between staged modules with statically enumerable exports."""
    modules = {
        path[:-3].replace("/", "."): tree
        for path, tree in trees.items()
        if not path.endswith("/__init__.py")
    }
    exports = {}
    for module, tree in modules.items():
        names = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                names.update(
                    n.id
                    for n in ast.walk(node)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                )
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
            elif not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
                break
        else:
            if "*" not in names and "__getattr__" not in names:
                exports[module] = names
    findings = []
    checked = 0
    for path, tree in trees.items():
        package = path.split("/")[:-1]
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom) or node.level > len(package):
                continue
            parts = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*parts, *([node.module] if node.module else [])])
            if module not in exports:
                continue
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("__"):
                    continue
                checked += 1
                if alias.name not in exports[module] and f"{module}.{alias.name}" not in modules:
                    findings.append(
                        f"{path}:{node.lineno} imports {alias.name} from {module}, which does not define it"
                    )
    return findings, checked


def parse_changes(changes):
    evidence = []
    trees = {}
    for path, change in changes.items():
        body = change["after"]
        if body is None:
            evidence.append(f"Staged removal of {path}")
            continue
        try:
            if path.endswith(".py"):
                compile(body, path, "exec", dont_inherit=True)
                trees[path] = ast.parse(body, path)
            elif path.endswith((".json", ".webmanifest")):
                parse_json_file(path, body)
            elif path.endswith(".svg"):
                if ElementTree.fromstring(body).tag not in {
                    "svg",
                    "{http://www.w3.org/2000/svg}svg",
                }:
                    raise ValueError("Expected an SVG root element")
            elif path.endswith((".mjs", ".cjs")):
                node = shutil.which("node")
                if not node:
                    evidence.append(f"Skipped syntax check for {path}: Node.js unavailable")
                    continue
                kind = "module" if path.endswith(".mjs") else "commonjs"
                check = subprocess.run(
                    [node, "--check", f"--input-type={kind}"],
                    input=body.encode(),
                    capture_output=True,
                    timeout=8,
                    cwd=Path(node).resolve().parent,
                    env={
                        k: v
                        for k, v in os.environ.items()
                        if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG"}
                    },
                )
                if check.returncode:
                    raise ValueError(check.stderr.decode(errors="replace")[:1000])
            elif path.endswith(".toml"):
                tomllib.loads(body)
            else:
                continue
        except (
            SyntaxError,
            ValueError,
            ElementTree.ParseError,
            OSError,
            subprocess.TimeoutExpired,
        ) as exc:
            return False, [clean(f"{path}: {exc}")[:1200]]
        evidence.append(f"Parsed {path}")
    findings, checked = check_python_imports(trees)
    if findings:
        return False, findings
    if checked:
        evidence.append(f"Checked {checked} explicit imports between staged Python modules")
    return True, evidence or ["No supported syntax checks for this change set."]


async def process(args, cwd, timeout=30, env=None, limit=16000, on_output=None):
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    result = bytearray()
    try:
        async with asyncio.timeout(timeout):
            while chunk := await proc.stdout.read(8192):
                result.extend(chunk)
                if len(result) > limit:
                    del result[:-limit]
                if on_output:
                    on_output(clean(result.decode(errors="replace")))
            await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode, clean(result.decode(errors="replace"))


async def sandbox(root, changes, image, argv, *, writable=False, name=None, timeout=60, on_output=None):
    results = await sandbox_commands(
        root, changes, image, [argv], writable=writable, name=name, timeout=timeout, on_output=on_output
    )
    return results[0]


async def sandbox_commands(root, changes, image, commands, *, writable=False, name=None, timeout=60, on_output=None):
    """Run sequential checks against one temporary overlay, stopping at the first failure."""
    if not re.fullmatch(r"[\w./:-]+(?:@sha256:[0-9a-f]{64})?", image):
        raise ValueError("Configure a preinstalled Docker image for sandboxed tests")
    docker = shutil.which("docker")
    if not docker:
        raise ValueError("Docker is unavailable")
    name = name or "ares-" + uuid4().hex
    if not re.fullmatch(r"ares-[0-9a-f]{32}", name):
        raise ValueError("Invalid Ares container identifier")
    with tempfile.TemporaryDirectory() as temp:
        staged = Path(temp)
        budget = 12_000_000
        for path in inventory(root):
            try:
                body, _ = read_text(root, path)
            except (OSError, ValueError):
                continue
            budget -= len(body.encode())
            if budget < 0:
                raise ValueError("Sandbox input exceeds 12 MB")
            dest = staged / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8", newline="")
        for path, c in changes.items():
            dest = staged / path
            if c["after"] is None:
                dest.unlink(missing_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(c["after"], encoding="utf-8", newline="")
        args = [
            docker,
            "run",
            "--name",
            name,
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--cpus=1",
            "--memory=256m",
            "--user=65534:65534",
            "--tmpfs",
            "/tmp:rw,nosuid,size=32m",
            "-v",
            f"{staged}:/work:{'rw' if writable else 'ro'}",
            "-w",
            "/work",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            image,
        ]
        os.chmod(staged, 0o755)
        if writable:
            for path in staged.rglob("*"):
                os.chmod(path, 0o777 if path.is_dir() else 0o666)
            os.chmod(staged, 0o777)
        results = []
        for argv in commands:
            try:
                code, log = await process([*args, *argv], root, timeout, on_output=on_output)
            finally:
                await process([docker, "rm", "-f", name], root, 10)
            results.append((code, log))
            if code:
                break
        return results
