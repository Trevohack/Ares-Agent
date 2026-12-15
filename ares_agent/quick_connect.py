"""Provider and text model selection without putting credentials in the prompt."""

from __future__ import annotations

import os
from dataclasses import replace

from .events import Decision
from .providers import ModelCatalog
from .security import clean
from .settings import PRESETS, Model, text_model


def provider_choices(cfg):
    choices = {}
    available = cfg.selectable_models()
    for conn in cfg.connections:
        count = sum(m.connection == conn.name for m in available)
        status = f"{count} saved" if conn.approved else "disabled"
        choices[f"{conn.name}  ·  {status}"] = conn.name
    presets = {"codex": "ChatGPT sign-in", "google": "Google Cloud sign-in"}
    for name, (_, _, env) in PRESETS.items():
        if env and os.getenv(env):
            presets[name] = f"{env} detected"
    for name, (_, _, env) in PRESETS.items():
        presets.setdefault(name, "API key setup" if env else "custom URL" if name == "custom" else "local")
    for name, label in presets.items():
        if name not in choices.values():
            choices[f"{name}  ·  {label}"] = name
    return choices


def offered_models(conn, records):
    """Keep advertised limits and avoid listing unsupported media endpoints."""
    offered = {}
    for name, limit in records:
        if (
            not isinstance(name, str) or not name.strip() or not name.isprintable()
            or len(name) > 256 or clean(name) != name or not text_model(name, conn.protocol)
        ):
            continue
        if conn.endpoint == PRESETS["openai"][1] and any(
            part in name.lower() for part in ("whisper", "moderation", "dall-e", "realtime", "audio", "image")
        ):
            continue
        window = limit if type(limit) is int and 256 <= limit <= 10**12 else 8192
        output = records.output_limit(name, window) if isinstance(records, ModelCatalog) else min(2048, window // 4)
        offered[name] = Model(
            conn.name, name, window=window, output=output,
            output_parameter="max_completion_tokens" if conn.endpoint == PRESETS["openai"][1] else "max_tokens",
        )
    return offered


async def choose_model(decide, provider, models):
    """Search or page a large catalog without changing the saved registry."""
    if not models:
        raise ValueError(f"No supported text models found for {provider}. Check /health or /config setup.")
    page_size = 9
    matches = list(models)
    offset = 0
    while True:
        names = matches[offset:offset + page_size]
        options = {f"{name}  ·  {models[name].window:,} ctx": name for name in names}
        choices = list(options)
        if offset:
            choices.append("Previous page")
        if offset + len(names) < len(matches):
            choices.append("Next page")
        if len(matches) < len(models):
            choices.append("Show all")
        if len(models) > page_size:
            choices.append("Find model…")
        caption = f"{len(matches)} matches" if matches else "No matches. Try another search."
        answer = await decide(Decision(
            f"{provider}  ·  {caption}",
            "Choose a base model for new missions. This selects the provider, clears single-model mode and keeps other connections saved.",
            (*choices, "Cancel"), choose_any=True, start_first=True,
        ))
        if answer in options:
            return models[options[answer]]
        if answer == "Next page":
            offset += page_size
        elif answer == "Previous page":
            offset -= page_size
        elif answer == "Show all":
            matches, offset = list(models), 0
        elif answer == "Find model…":
            query = await decide(Decision(provider, "Enter part of a model ID.", freeform=True))
            if query:
                matches, offset = [m for m in models if query.casefold() in m.casefold()], 0
        else:
            return None


def save_choice(cfg, directory, conn, model):
    """Commit only the selected model. Keep hand-tuned metadata on reconnect."""
    previous = next((c for c in cfg.connections if c.name == conn.name), None)
    if previous and previous != conn:
        raise ValueError("Connection settings changed. Run /connect again.")
    models = list(cfg.models)
    for i, saved in enumerate(models):
        if saved.ref == model.ref:
            models[i] = replace(saved, available=True)
            break
    else:
        models.append(model)
    updated = replace(
        cfg, connections=cfg.connections if previous else [*cfg.connections, conn],
        models=models, preferred_provider=conn.name, base_model=model.ref, only_model="",
    )
    updated.save(directory)
    cfg.connections, cfg.models = updated.connections, updated.models
    cfg.preferred_provider, cfg.base_model, cfg.only_model = conn.name, model.ref, ""
