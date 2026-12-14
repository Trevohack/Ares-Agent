"""Provider connections are user-owned, independent of the working repository."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from platformdirs import user_data_path

from .config import atomic_json
from .domain import Mode
from .efficiency import styles
from .google_provider import GOOGLE_PROTOCOLS, endpoint_project
from .security import register_secret

PRESETS = {
    "openai": ("chat", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    "anthropic": ("messages", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "gemini": ("gemini", "https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
    "kimi": ("chat", "https://api.moonshot.ai/v1", "MOONSHOT_API_KEY"),
    "deepseek": ("chat", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "openrouter": ("chat", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "mistral": ("chat", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "xai": ("chat", "https://api.x.ai/v1", "XAI_API_KEY"),
    "groq": ("chat", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "ollama": ("chat", "http://localhost:11434/v1", ""),
    "local": ("chat", "http://localhost:8000/v1", ""),
    "custom": ("chat", "", ""),
}
CODEX_ENDPOINT = "https://chatgpt.com"
DEFAULT_RUN_SECONDS = 900


def text_model(model_id: str, protocol: str) -> bool:
    if re.search(r"(?:^|[-/])(?:tts|embedding|imagen|veo)(?:[-/]|$)", model_id, re.I):
        return False
    if protocol in {"gemini", "vertex-gemini"}:
        return not re.search(
            r"(?:^|[-/])(?:image|audio|live|computer-use|antigravity|deep-research)(?:[-/]|$)",
            model_id, re.I,
        )
    return True


def home() -> Path:
    return Path(os.getenv("ARES_HOME") or user_data_path("ares-agent", appauthor=False)).resolve()


def bounded(number, minimum=0, maximum=10**12):
    if (
        isinstance(number, bool)
        or not isinstance(number, (int, float))
        or not math.isfinite(number)
        or not minimum <= number <= maximum
    ):
        raise ValueError(f"Numeric value must be between {minimum} and {maximum}")
    return number


@dataclass
class Connection:
    name: str
    protocol: str
    endpoint: str
    key_env: str = ""
    keyring_ref: str = ""
    approved: bool = False

    def __post_init__(self):
        u = urlsplit(self.endpoint)
        try:
            local = ipaddress.ip_address(u.hostname or "").is_loopback
        except ValueError:
            local = u.hostname == "localhost"
        if (
            not u.hostname
            or u.username
            or u.password
            or u.query
            or u.fragment
            or "\\" in self.endpoint
            or (u.scheme != "https" and not (u.scheme == "http" and local))
        ):
            raise ValueError(
                "Endpoints require HTTPS, or HTTP on loopback, without embedded credentials"
            )
        if self.protocol not in {"chat", "messages", "gemini", "codex"} | GOOGLE_PROTOCOLS or not re.fullmatch(
            r"[\w.-]{1,64}", self.name
        ):
            raise ValueError("Invalid connection name or protocol")
        if (
            type(self.approved) is not bool
            or self.key_env
            and not re.fullmatch(r"[A-Z][A-Z0-9_]*", self.key_env)
        ):
            raise ValueError("Invalid sharing or credential settings")
        self.endpoint = self.endpoint.rstrip("/")
        if self.protocol in GOOGLE_PROTOCOLS:
            endpoint_project(self.endpoint, self.protocol)
            if self.key_env or self.keyring_ref:
                raise ValueError("Google sign-in connections do not accept stored API keys")
        if self.protocol == "codex" and (
            self.endpoint != CODEX_ENDPOINT or self.key_env or self.keyring_ref
        ):
            raise ValueError(
                "Codex connections use the official ChatGPT session without API credentials"
            )

    def credential(self) -> str:
        if self.key_env and (value := os.getenv(self.key_env)):
            return register_secret(value)
        if self.keyring_ref:
            from .setup import native_ring

            try:
                value = native_ring().get_password("ares-agent", self.keyring_ref)
            except Exception:
                raise ValueError(
                    "OS keyring unavailable. Configure an environment credential."
                ) from None
            if value:
                return register_secret(value)
        if self.key_env or self.keyring_ref:
            raise ValueError(f"Missing credential for {self.name}")
        return ""


@dataclass
class Model:
    connection: str
    id: str
    window: int = 8192
    output: int = 1024
    input_price: float | None = None
    output_price: float | None = None
    quality: int = 3
    latency: float = 4.0
    preference: float = 0
    capabilities: list[str] = field(default_factory=list)
    efforts: list[str] = field(default_factory=list)
    available: bool = True
    output_parameter: str = "max_tokens"
    rpm: int = 0
    tier: str = "standard"

    @property
    def ref(self):
        return f"{self.connection}/{self.id}"

    def __post_init__(self):
        if not self.id or any(ord(c) < 32 for c in self.id):
            raise ValueError("Invalid model identifier")
        bounded(self.window, 256)
        bounded(self.output, 1, self.window)
        bounded(self.quality, 1, 5)
        bounded(self.latency, 0.001)
        bounded(self.rpm, 0)
        if any(type(n) is not int for n in (self.window, self.output, self.quality, self.rpm)):
            raise ValueError(
                "Model windows, output limits, quality and request rates must be integers"
            )
        bounded(self.preference, -1, 1)
        for value in (self.input_price, self.output_price):
            if value is not None:
                bounded(value)
        if self.output_parameter not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Invalid output limit parameter")
        if self.tier not in {"standard", "fast", "balanced", "advanced"}:
            raise ValueError("Model tier must be standard, fast, balanced or advanced")


@dataclass
class Config:
    connections: list[Connection] = field(default_factory=list)
    models: list[Model] = field(default_factory=list)
    mode: str = "AUTO"
    preferred_provider: str = ""
    base_model: str = ""
    only_model: str = ""
    access_mode: str = "review"
    response_style: str = "concise"
    reduced_motion: bool = False
    budget: float | None = None
    tokens: int | None = None
    seconds: int = DEFAULT_RUN_SECONDS
    retries: int = 1
    repairs: int = 1
    auto_title: bool = False
    auto_apply_new: bool = True
    roles: dict[str, str] = field(default_factory=dict)
    efforts: dict[str, str] = field(default_factory=dict)
    workflow: list[str] = field(default_factory=list)
    sandbox_image: str = ""
    research_hosts: list[str] = field(default_factory=list)
    plugins: dict[str, list[str]] = field(default_factory=dict)
    mcp_servers: dict[str, list[str]] = field(default_factory=dict)
    provider_parallelism: int = 2
    verification_commands: list[list[str]] = field(default_factory=list)

    def validate(self):
        Mode(self.mode)
        if type(self.provider_parallelism) is not int or not 1 <= self.provider_parallelism <= 4:
            raise ValueError("provider_parallelism must be between 1 and 4")
        if not isinstance(self.verification_commands, list) or any(
            not isinstance(argv, list) or not argv or not all(
                isinstance(arg, str) and arg and len(arg) < 4096 for arg in argv
            ) for argv in self.verification_commands
        ):
            raise ValueError("verification_commands must contain nonempty argv arrays")
        if self.access_mode not in {"review", "full"}:
            raise ValueError("Access must be review or full")
        if type(self.auto_apply_new) is not bool:
            raise ValueError("auto_apply_new must be true or false")
        if self.response_style not in styles():
            raise ValueError("Invalid response style")
        if self.tokens is not None:
            if type(self.tokens) is not int:
                raise ValueError("Token cap must be an integer or null for adaptive budgeting")
            bounded(self.tokens, 1, 10**9)
        for val, low, high in [
            (self.seconds, 1, 86400),
            (self.retries, 0, 5),
            (self.repairs, 0, 5),
        ]:
            if type(val) is not int:
                raise ValueError("Token, time, retry and repair limits must be integers")
            bounded(val, low, high)
        if self.budget is not None:
            bounded(self.budget)
        names = {c.name for c in self.connections}
        if (
            len(names) != len(self.connections)
            or len({m.ref for m in self.models}) != len(self.models)
            or any(m.connection not in names for m in self.models)
        ):
            raise ValueError("Model registry contains duplicate or unknown connections")
        if self.preferred_provider and not any(
            c.name == self.preferred_provider and c.approved for c in self.connections
        ):
            raise ValueError("Preferred provider must be an approved connection")

    def project_providers(self) -> list[str]:
        selected = self.only_model or (self.base_model if self.mode != "AUTO" else "")
        model = next((m for m in self.selectable_models() if m.ref == selected), None)
        if model:
            return [model.connection]
        if self.preferred_provider:
            return [self.preferred_provider]
        return [c.name for c in self.connections if c.approved]

    def selectable_models(self):
        approved = {c.name for c in self.connections if c.approved}
        return [
            m
            for m in self.models
            if m.connection in approved
            and m.available
            and text_model(m.id, self.connection(m.connection).protocol)
        ]

    def resolve_model(self, ref):
        exact = [m for m in self.selectable_models() if m.ref.casefold() == ref.casefold()]
        bare = [m for m in self.selectable_models() if m.id.casefold() == ref.casefold()]
        matches = exact or bare
        if len(matches) != 1:
            raise ValueError("Choose an approved text model by its provider/model ID")
        return matches[0]

    def select_provider(self, value: str) -> None:
        if value != "auto" and not any(c.name == value and c.approved for c in self.connections):
            raise ValueError("Select auto or an approved provider from ares config")
        self.preferred_provider = "" if value == "auto" else value
        self.base_model = self.only_model = ""

    @classmethod
    def load(cls, directory: Path):
        path = directory / "runtime.json"
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.pop("budget_format", 1) == 1 and data.get("tokens") == 120000:
            data["tokens"] = None
        data["connections"] = [Connection(**c) for c in data.get("connections", [])]
        data["models"] = [Model(**m) for m in data.get("models", [])]
        cfg = cls(**data)
        cfg.validate()
        return cfg

    def save(self, directory):
        self.validate()
        atomic_json(directory / "runtime.json", {**asdict(self), "budget_format": 2})

    def connection(self, name):
        return next(c for c in self.connections if c.name == name)
