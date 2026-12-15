"""Small, fixed-width provider marks for the live Hive diagram."""

from __future__ import annotations

import re
from functools import lru_cache

# 18 × 16 dots packed into 9 × 4 terminal cells. Keep these precomputed so
# redrawing at animation speed never rasterizes or fetches assets.
_MARKS = {
    "OpenAI": ("#7ce4c3", (
        " ⢠⠞⡏⠛⢉⡷⡄ ",
        "⢰⣏⡀⡷⠚⢯⣀⠙⡆",
        "⠸⣄⠉⣳⡤⢾⠈⣹⠇",
        " ⠘⢾⣁⣤⣸⡴⠃ ",
    )),
    "Claude": ("#ff9e77", (
        "  ⢶⡀⡇⣰⠆⣀ ",
        " ⠛⢶⣿⣿⣿⣞⣉⡀",
        "⠈⣉⡽⣿⣿⣿⠷⣤ ",
        " ⠉⠰⠏⢸⠈⠷  ",
    )),
    "Gemini": ("#86b7ff", (
        "   ⢀⣿⡀   ",
        "⣀⣀⣴⣿⣿⣿⣦⣀⣀",
        "⠉⠉⠻⣿⣿⣿⠟⠉⠉",
        "   ⠈⣿⠁   ",
    )),
    "Kimi": ("#8bc8ff", (
        " ⣶⡆ ⢀⣴⠰⣿⠆",
        " ⣿⣧⣴⠟⠁   ",
        " ⣿⡟⠻⣦⡀   ",
        " ⠿⠇ ⠈⠻⠦  ",
    )),
    "DeepSeek": ("#709eff", (
        "      ⢀  ",
        "⢀⣤⠶⣶⣦⣄⣸⣷⠞",
        "⠻⣿⣶⣿⣛⣩⡶⠃ ",
        "  ⠉⠛⠻⠅   ",
    )),
    "Mistral": ("#ffb44e", (
        "⣿⣿⣀⡀ ⢀⣀⣿⣿",
        "⣿⣿⣿⣧⣤⣼⣿⣿⣿",
        "⣿⣿⠛⠛⠛⠛⠛⣿⣿",
        "⣿⣿⣶⡆ ⢰⣶⣿⣿",
    )),
    "xAI": ("#e9eef8", (
        "⠈⢿⣦⡀ ⢀⣴⡿⠋",
        "  ⠙⢿⣤⡾⠋  ",
        "  ⣠⡾⠛⣷⣄  ",
        "⣠⣾⠟⠁ ⠈⠻⣷⡀",
    )),
    "Groq": ("#ff866d", (
        " ⢠⣶⠿⠿⣶⡄  ",
        " ⣿⡇  ⢸⣿  ",
        " ⠘⠿⣶⣶⢿⣿  ",
        "   ⣤⣤⡾⠋  ",
    )),
    "OpenRouter": ("#b7b5ff", (
        "     ⣠⣾⣷⡄",
        "⣀⣀⣀⣠⡾⠋⠸⠋ ",
        "⠉⠉⠉⠙⢷⣄⢰⣄ ",
        "     ⠙⢿⡿⠃",
    )),
    "Qwen": ("#bda6ff", (
        " ⢠⣤⣤⡤ ⡀  ",
        " ⢸⣿⡏⠛⢾⣿⣶ ",
        "  ⣼⣇⣤⡾⠻⠏ ",
        "  ⠸⠿⠟⠃   ",
    )),
    "Ollama": ("#d8e1ee", (
        "  ⣾⣷ ⣾⣷  ",
        " ⢰⡏⣉⠉⣉⢹⡆ ",
        " ⠈⢷⣀⣒⣀⡾⠁ ",
        " ⣴⠒⠋ ⠙⠒⣦ ",
    )),
    "Local": ("#6cd7df", (
        " ⣀⣶⣀⣶⣀⣶⣀ ",
        "⣒⣿ ⣶⣶⣶ ⣿⣒",
        "⠭⣿ ⠿⠿⠿ ⣿⠭",
        " ⠉⠿⠉⠿⠉⠿⠉ ",
    )),
    "Custom": ("#a7b7ca", (
        " ⢠⠴⠚⠛⠓⠦⡄ ",
        "⢠⡏⣀ ⣀ ⣀⢹⡄",
        "⠘⣇⠉ ⠉ ⠉⣸⠃",
        " ⠘⠲⢤⣤⡤⠖⠃ ",
    )),
}

_PROVIDERS = {
    "codex": "OpenAI", "openai": "OpenAI", "chatgpt": "OpenAI",
    "anthropic": "Claude", "claude": "Claude",
    "google": "Gemini", "gemini": "Gemini",
    "moonshot": "Kimi", "moonshotai": "Kimi", "kimi": "Kimi",
    "deepseek": "DeepSeek", "mistral": "Mistral", "mistralai": "Mistral",
    "xai": "xAI", "x-ai": "xAI", "groq": "Groq", "qwen": "Qwen",
    "openrouter": "OpenRouter", "ollama": "Ollama", "local": "Local",
}
_PROTOCOLS = {
    "codex": "OpenAI", "messages": "Claude", "gemini": "Gemini",
    "vertex-gemini": "Gemini", "vertex-chat": "Gemini",
}
_FAMILIES = {
    **_PROVIDERS, "gpt": "OpenAI", "o1": "OpenAI", "o3": "OpenAI", "o4": "OpenAI",
    "gemma": "Gemini", "grok": "xAI", "codestral": "Mistral", "mixtral": "Mistral",
}


@lru_cache(maxsize=256)
def _provider(model_ref: str, protocol: str) -> str:
    parts = (model_ref or "").casefold().split("/")
    protocol = (protocol or "").casefold()
    if protocol == "codex":
        return "OpenAI"
    host = _PROVIDERS.get(parts[0])
    # OpenRouter and Google Model Garden can host other providers' models.
    if host and host not in {"OpenRouter", "Gemini"}:
        return host
    for part in reversed(parts):
        if provider := _PROVIDERS.get(part):
            return provider
        prefix = re.split(r"[-:._]", part, maxsplit=1)[0]
        if provider := _FAMILIES.get(prefix):
            return provider
        if re.fullmatch(r"qwen[0-9]+", prefix):
            return "Qwen"
    return _PROTOCOLS.get(protocol, "Custom")


def provider_art(model_ref: str, protocol: str = "") -> tuple[str, ...]:
    """Return the four braille rows, including alignment spaces."""
    return _MARKS[_provider(model_ref, protocol)][1]


def provider_style(model_ref: str, protocol: str = "") -> tuple[str, str]:
    """Return a fixed display name and a terminal foreground color."""
    name = _provider(model_ref, protocol)
    return name, _MARKS[name][0]
