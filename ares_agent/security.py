"""Shared ingress, egress and workspace policy."""

import hashlib
import json
import os
import re
import stat
import tokenize
from io import StringIO
from pathlib import Path

ASSIGN = re.compile(
    r"(?im)(\b(?:[\w-]*(?:api[_-]?key|password|passwd|token|secret|credential|authorization)[\w-]*)\b[\"']?\s*[:=]\s*[\"']?)(?!\[redacted\])[^\s\"',;}{]{4,}"
)
TOKENS = re.compile(
    r"(?i)(?:\bBearer[ \t]+[A-Za-z0-9._~+/=-]+|\b(?:sk-|gh[pousr]_|github_pat_|AIza|AKIA)[A-Za-z0-9_.-]{10,}|-----BEGIN [^\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\n]*PRIVATE KEY-----|\Z))"
)
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
SKIP = {
    ".git",
    ".hg",
    ".svn",
    ".ares",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "dist",
    "build",
    ".ssh",
    ".aws",
    ".github",
    ".vscode",
    ".idea",
    ".gitmodules",
    ".gitattributes",
    "sitecustomize.py",
    "usercustomize.py",
    "conftest.py",
}
SUFFIXES = {
    ".py",
    ".md",
    ".txt",
    ".toml",
    ".json",
    ".jsonc",
    ".yaml",
    ".yml",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".css",
    ".html",
    ".htm",
    ".sql",
    ".prisma",
    ".rs",
    ".go",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".csv",
    ".xml",
    ".tcss",
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".scss",
    ".sass",
    ".less",
    ".svg",
    ".webmanifest",
    ".vue",
    ".svelte",
    ".astro",
    ".mdx",
    ".glsl",
    ".vert",
    ".frag",
    ".wgsl",
    ".graphql",
    ".gql",
    ".hbs",
    ".njk",
    ".ejs",
    ".pug",
    ".liquid",
}
PROJECT_NAMES = {
    ".gitignore",
    ".editorconfig",
    ".prettierignore",
    ".prettierrc",
    ".prettierrc.json",
    ".dockerignore",
    ".browserslistrc",
    ".nvmrc",
    "license",
    "dockerfile",
    ".env.example",
    "yarn.lock",
    "bun.lock",
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
SENSITIVE_NAME = re.compile(r"secret|credential|password|passwd|private[_-]?key|\.env\b", re.I)
CREDENTIAL_FILES = re.compile(r"(?:secrets?|credentials?|passwords?|passwd|private[_-]?keys?)(?:[._-](?:local|prod(?:uction)?|dev(?:elopment)?|backup|store|vault))?", re.I)
JS_SUFFIXES = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
SOURCE_SUFFIXES = JS_SUFFIXES | {
    ".py", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".html", ".htm", ".css",
    ".scss", ".sass", ".less", ".vue", ".svelte", ".astro",
}
JS_LITERALS = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\[\s\S]|[^'\\])*'|\"(?:\\[\s\S]|[^\"\\])*\"|`(?:\\[\s\S]|[^`\\])*`")
JS_REFERENCE = re.compile(
    r"(?:await\s+)?(?:"
    r"(?:env|Deno\.env|form|formData|searchParams)\.get\(\s*['\"][\w.-]+['\"]\s*\)"
    r"|[$A-Za-z_][\w$]*(?:(?:\?\.|\.)[$A-Za-z_][\w$]*)*(?:\(\s*\))?"
    r")(?:\s*(?:\?\?|\|\|)\s*(?:''|\"\"))?(?=[ \t]*[,;)}\]\n]|[ \t]*\Z)"
)


def review_new_path(name):
    leaf = Path(name)
    return leaf.name.lower() in {
        ".env.example",
        "dockerfile",
    }


def supported_name(leaf):
    return leaf.name.lower() in PROJECT_NAMES or (
        not leaf.name.startswith(".") and leaf.suffix.lower() in SUFFIXES
    )


def sensitive_filename(name):
    *parents, filename = name.split("/")
    leaf = Path(filename)
    if leaf.suffix.lower() in SOURCE_SUFFIXES:
        # Source modules can legitimately implement credential handling. Keep
        # conventional credential containers protected and inspect source bytes.
        if re.fullmatch(r"(?:secrets?|private[_-]?keys?)", leaf.stem, re.I):
            return True
        in_source_tree = parents and parents[0].casefold() in {
            "src", "app", "lib", "tests", "components", "pages",
        }
        return not in_source_tree and any(CREDENTIAL_FILES.fullmatch(p) for p in [*parents, leaf.stem])
    return bool(SENSITIVE_NAME.search("/".join(parents) if filename.lower() == ".env.example" else name))


class WorkspaceIssue(ValueError):
    """A proposed workspace operation can be revised by the agent and user."""

    def __init__(self, name, reason):
        self.summary = ""
        self.name = clean(str(name)).replace("\n", " ")[:400]
        super().__init__(f"{self.name}: {reason}")


class CredentialContentIssue(WorkspaceIssue):
    """A generated proposal needs to replace a credential literal with a reference."""


def python_credential_literals(body):
    matches = list(ASSIGN.finditer(body))
    if not matches:
        return False
    try:
        offsets = [0]
        for line in body.splitlines(keepends=True):
            offsets.append(offsets[-1] + len(line))
        names = {
            offsets[token.start[0] - 1] + token.start[1]
            for token in tokenize.generate_tokens(StringIO(body).readline)
            if token.type == tokenize.NAME
        }
    except (tokenize.TokenError, IndentationError):
        return True
    # A Python identifier is a reference. Values inside strings and comments
    # still need inspection, including dictionary fields and config snippets.
    return any(match.end(1) not in names for match in matches)


def javascript_credential_literals(body):
    # Recognize bare member expressions in executable source. An identical
    # value in a quoted assignment, string or comment remains under inspection.
    literals = iter(JS_LITERALS.finditer(body))
    literal = next(literals, None)
    for match in ASSIGN.finditer(body):
        position = match.end(1)
        while literal is not None and literal.end() <= position:
            literal = next(literals, None)
        if match[1].endswith(("'", '"')) or (literal is not None and literal.start() <= position):
            return True
        if not JS_REFERENCE.match(body, position):
            return True
    return False


def check_text(name, body):
    inspected = body.replace("\r\n", "\n")
    if Path(name).name.lower() == ".env.example":
        for line in body.splitlines():
            if (
                line.strip()
                and not line.lstrip().startswith("#")
                and not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*\s*=\s*", line.strip())
            ):
                raise WorkspaceIssue(
                    name,
                    "Use empty NAME= entries in the environment template and document sample values separately",
                )
        # Mark empty values in the inspection copy so the redactor cannot
        # mistake the next declaration for a multiline credential.
        inspected = re.sub(r"(?m)^([ \t]*[A-Za-z_][A-Za-z_0-9]*[ \t]*=)[ \t]*$", r'\1""', inspected)
    if clean(inspected) == inspected:
        return
    filename = Path(name).name
    if filename in {"package.json", "package-lock.json"} and safe_npm_metadata(
        inspected, include_tree=filename == "package-lock.json"
    ):
        return
    if _CONTROLS.search(inspected):
        raise WorkspaceIssue(name, "File contains non-text control characters")
    known_secret = TOKENS.search(inspected) or any(
        value in inspected for value in (*env_secrets(), *_CONFIGURED_SECRETS.copy())
    )
    if not known_secret:
        suffix = Path(filename).suffix.lower()
        if suffix == ".py" and not python_credential_literals(inspected):
            return
        if suffix in JS_SUFFIXES and not javascript_credential_literals(inspected):
            return
    raise CredentialContentIssue(name, "File contains protected data. Use an environment or keyring reference for credentials.")


def safe_npm_metadata(body, *, include_tree):
    # A package named js-tokens or jsonwebtoken is indexed by name in npm's
    # dependency maps. Ignore only registry version syntax at those locations.
    secrets = (*env_secrets(), *_CONFIGURED_SECRETS.copy())
    if TOKENS.search(body) or _CONTROLS.search(body) or any(secret in body for secret in secrets):
        return False

    def unique(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise ValueError("Duplicate package metadata key")
        return result

    try:
        manifest = json.loads(body, object_pairs_hook=unique)
        if not isinstance(manifest, dict):
            return False
        packages = manifest.get("packages", {}) if include_tree else {}
        entries = [manifest, *packages.values()] if isinstance(packages, dict) else [manifest]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for section in (
                "dependencies",
                "devDependencies",
                "peerDependencies",
                "optionalDependencies",
            ):
                versions = entry.get(section)
                if isinstance(versions, dict):
                    for name, version in versions.items():
                        if (
                            isinstance(version, str)
                            and not any(secret in version for secret in secrets)
                            and re.fullmatch(
                                r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*", name
                            )
                            and re.fullmatch(
                                r"(?:latest|next|beta|alpha|\*|[0-9vxX*.<>=^~|+ -]*\d\.[0-9A-Za-zvxX*.<>=^~|+ -]*)",
                                version,
                                re.I,
                            )
                        ):
                            versions[name] = ""
        serialized = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
        return clean(serialized) == serialized
    except (ValueError, RecursionError):
        return False


PRIVATE_DIRECTORIES: set[Path] = set()
_CONFIGURED_SECRETS: set[str] = set()


def register_secret(value: str) -> str:
    if len(value) >= 4:
        _CONFIGURED_SECRETS.add(value)
    return value


def private_path(path):
    return any(path.is_relative_to(directory) for directory in PRIVATE_DIRECTORIES)


def redact(value: str, secrets=()) -> str:
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[redacted]")
    value = ASSIGN.sub(r"\1[redacted]", TOKENS.sub("[redacted]", value))
    return _CONTROLS.sub("", value.replace("\r\n", "\n"))


def env_secrets():
    return tuple(
        v
        for k, v in os.environ.items()
        if len(v) >= 4 and re.search(r"key|secret|passw|token|credential", k, re.I)
    )


def clean(value: str) -> str:
    return redact(value, (*env_secrets(), *_CONFIGURED_SECRETS.copy()))


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


NPM_LOCK_LIMIT = 4 * 1024 * 1024


def path_for(root: Path, name: str, *, image=False) -> Path:
    if (
        not isinstance(name, str)
        or not name
        or clean(name) != name
        or "\\" in name
        or ":" in name
        or name.startswith("/")
        or len(name) > 400
    ):
        raise WorkspaceIssue(name, "Expected a workspace-relative POSIX path")
    parts = name.split("/")
    if any(
        p in {".", "..", ""}
        or (p.startswith(".") and not (i == len(parts) - 1 and p.lower() in PROJECT_NAMES))
        or p.casefold() in SKIP
        or p.endswith((" ", "."))
        or re.search(r'[<>|*?"\x00-\x1f]', p)
        or re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", p)
        for i, p in enumerate(parts)
    ):
        raise WorkspaceIssue(name, "Protected or invalid workspace path")
    path = root.resolve()
    for i, p in enumerate(parts):
        path /= p
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise WorkspaceIssue(name, "Linked paths are protected")
        if i < len(parts) - 1 and path.is_file():
            raise WorkspaceIssue(name, "A parent component is an existing file")
    if (
        private_path(path.resolve())
        or not path.resolve().is_relative_to(root.resolve())
        or sensitive_filename(name)
    ):
        raise WorkspaceIssue(name, "Protected location or credential filename")
    if not (path.suffix.lower() in IMAGE_SUFFIXES if image else supported_name(path)):
        raise WorkspaceIssue(
            name,
            "Unsupported file type. Use a project text format such as SVG for artwork, or document an external asset",
        )
    if (info := path.stat() if path.exists() else None) is not None:
        limit = 12 * 1024 * 1024 if image else NPM_LOCK_LIMIT if path.name == "package-lock.json" else 256_000
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise WorkspaceIssue(name, f"Expected an unlinked regular file at most {limit:,} bytes")
    return path


def read_text(root, name):
    path = path_for(root, name)
    raw = path.read_bytes()
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise WorkspaceIssue(name, "Only UTF-8 source files can be read") from None
    check_text(name, body)
    return body, digest(raw)
