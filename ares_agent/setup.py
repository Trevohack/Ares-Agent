"""Interactive, repeatable setup for named connections. Secrets never enter JSON."""

import getpass
import hashlib
import re
from dataclasses import replace
from uuid import uuid4

from .providers import ModelCatalog, Transport
from .settings import CODEX_ENDPOINT, PRESETS, Connection, Model


def choose(prompt, default=""):
    value = input(f"{prompt}" + (f" [{default}]" if default else "") + " > ").strip()
    return value or default


def native_ring():
    import keyring

    backend = keyring.get_keyring()
    implementations = getattr(backend, "backends", [backend])
    for impl in implementations:
        if type(impl).__module__ in {
            "keyring.backends.Windows",
            "keyring.backends.macOS",
            "keyring.backends.SecretService",
            "keyring.backends.libsecret",
            "keyring.backends.kwallet",
        }:
            return impl
    raise ValueError(
        "No supported OS keyring available. Configure an environment variable instead."
    )


async def setup_codex(cfg, directory, *, device=False, model_ids=(), login_if_needed=True):
    from .codex_provider import SIGN_IN, CodexSignInRequired, account_catalog, login

    existing = next((c for c in cfg.connections if c.name == "codex"), None)
    if existing and existing.protocol != "codex":
        raise ValueError("The connection name codex is already used by another provider")
    signed_in, records = await account_catalog()
    if not signed_in:
        if not login_if_needed:
            raise CodexSignInRequired(SIGN_IN)
        print("Complete the ChatGPT sign-in opened by the Codex CLI.", flush=True)
        await login(device=device)
        signed_in, records = await account_catalog()
    if not signed_in:
        raise CodexSignInRequired(SIGN_IN)
    available = {
        model_id: record
        for record in records
        if isinstance(model_id := record.get("model") or record.get("id"), str)
        and not record.get("hidden")
        and "text" in record.get("inputModalities", ["text"])
    }
    if not available:
        raise ValueError("No text models are available for this Codex account")
    default = next(
        (name for name, record in available.items() if record.get("isDefault")),
        next(iter(available)),
    )

    def newest(*families):
        matches = [name for name in available if name.rsplit("-", 1)[-1] in families]
        return max(
            matches, key=lambda name: tuple(int(n) for n in re.findall(r"\d+", name)), default=None
        )

    balanced = default if default.endswith("-sol") else newest("sol") or default
    advanced = balanced.removesuffix("-sol") + "-astra"
    if advanced not in available:
        advanced = newest("astra")
    fast = [newest("luna"), newest("terra", "terres")]
    profiles = {
        name: tier
        for name, tier in [
            (balanced, "balanced"), (advanced, "advanced"), *((name, "fast") for name in fast),
        ]
        if name
    }
    kept = [m.id for m in cfg.models if m.connection == "codex" and m.id in available]
    selected = tuple(
        dict.fromkeys(model_ids or [*profiles, *kept])
    )
    if set(selected) - available.keys():
        raise ValueError("Select an available model from ares codex models")
    registry = [m for m in cfg.models if m.connection != "codex"]
    for model_id in selected:
        record = available[model_id]
        efforts = [
            item["reasoningEffort"]
            for item in record.get("supportedReasoningEfforts", [])
            if isinstance(item.get("reasoningEffort"), str)
        ]
        registered = next(
            (m for m in cfg.models if m.connection == "codex" and m.id == model_id), None
        )
        tier = profiles.get(
            model_id,
            {"sol": "balanced", "astra": "advanced", "terra": "fast", "terres": "fast", "luna": "fast"}.get(
                model_id.rsplit("-", 1)[-1], "standard"
            ),
        )
        quality = {"fast": 2, "balanced": 3, "advanced": 5}.get(tier, 3)
        registry.append(
            replace(
                registered,
                efforts=efforts,
                available=True,
                tier=tier,
                quality=quality if registered.tier == "standard" else registered.quality,
                window=65536 if registered.window == 32768 else registered.window,
            )
            if registered
            else Model(
                "codex",
                model_id,
                window=65536,
                output=4096,
                capabilities=["json"],
                efforts=efforts,
                quality=quality,
                tier=tier,
            )
        )
    update = replace(
        cfg,
        models=registry,
        connections=[c for c in cfg.connections if c.name != "codex"]
        + [Connection("codex", "codex", CODEX_ENDPOINT, approved=True)],
        preferred_provider="codex", base_model="", only_model="",
    )
    update.save(directory)
    cfg.models, cfg.connections = update.models, update.connections
    cfg.select_provider("codex")
    return selected


async def setup_google(
    cfg, directory, *, project="", location="", model_ids=(), openapi=False, no_browser=False
):
    from .google_provider import (
        GoogleCredentials,
        GoogleSignInRequired,
        endpoint,
        login,
        validate_model,
    )

    protocol = "vertex-chat" if openapi else "vertex-gemini"
    name = "google-model-garden" if openapi else "google"
    existing = next((c for c in cfg.connections if c.name == name), None)
    if existing and existing.protocol != protocol:
        raise ValueError(f"The connection name {name} is already used by another provider")
    if existing:
        saved_project, _, saved_location = existing.endpoint.split("/projects/", 1)[1].partition("/locations/")
        saved_location = saved_location.split("/", 1)[0]
    else:
        saved_project, saved_location = "", "global"
    project = project or choose("Google Cloud project ID", saved_project)
    location = location or choose("Vertex AI location", saved_location)
    url = endpoint(project, location, protocol)
    model_ids = model_ids or choose(
        "Vertex AI model IDs (comma separated)",
        ", ".join(m.id for m in cfg.models if m.connection == name),
    ).split(",")
    selected = tuple(dict.fromkeys(value.strip() for value in model_ids if value.strip()))
    if not selected:
        raise ValueError("Enter at least one Vertex AI model ID")
    for model_id in selected:
        validate_model(model_id, protocol)
    if choose(f"Allow project context to reach {url} and use its Google Cloud billing? [y/N]", "n").lower() not in {"y", "yes"}:
        raise ValueError("Connection setup cancelled.")
    credentials = GoogleCredentials()
    try:
        await credentials.token()
    except GoogleSignInRequired:
        if choose("Start Google sign-in? This may replace existing local ADC. [y/N]", "n").lower() not in {"y", "yes"}:
            raise ValueError("Google connection setup cancelled.")
        await login(no_browser=no_browser)
        await credentials.token()

    registered = {m.id: m for m in cfg.models if m.connection == name}
    registry = [m for m in cfg.models if m.connection != name]
    for model_id in selected:
        model = registered.get(model_id)
        if model:
            registry.append(replace(model, available=True))
        else:
            # Discovery is project-specific. Use conservative local limits until configured.
            registry.append(Model(
                name, model_id, window=32768, output=4096,
                capabilities=[] if openapi else ["json", "vision"],
                tier="fast" if "flash" in model_id else "standard",
            ))
    update = replace(
        cfg, models=registry,
        connections=[c for c in cfg.connections if c.name != name]
        + [Connection(name, protocol, url, approved=True)],
        preferred_provider=name, base_model="", only_model="",
    )
    update.save(directory)
    cfg.connections, cfg.models = update.connections, update.models
    cfg.select_provider(name)
    print("Google sign-in checked. Model access will be checked on the first request.")
    return tuple(f"{name}/{model_id}" for model_id in selected)


async def wizard(cfg, directory, transport=None, *, preset=None):
    print("ARES AGENT   /   PROVIDER SETUP\n" + "  ".join(("codex", "google", *PRESETS)))
    preset = preset or choose("Provider", "openai").lower()
    if preset == "google":
        await google_wizard(cfg, directory)
        return
    if preset == "codex":
        if choose(
            "Allow new Ares projects to use the signed-in ChatGPT account? [y/N]", "n"
        ).lower() not in {"y", "yes"}:
            raise ValueError("Connection setup cancelled.")
        models = await setup_codex(cfg, directory)
        print("Connected ChatGPT via Codex · " + ", ".join(models))
        return
    if preset not in PRESETS:
        raise ValueError("Unknown provider")
    protocol, default_url, env = PRESETS[preset]
    name = choose("Connection name", preset)
    if any(c.name == name for c in cfg.connections):
        raise ValueError(
            "Connection name is already used. Select a new name to add a model or key."
        )
    endpoint = choose("API base URL", default_url)
    c = Connection(name, protocol, endpoint)
    if choose(
        f"Allow project prompts, selected sources and handoffs to {c.endpoint}? [y/N]", "n"
    ).lower() not in {"y", "yes"}:
        raise ValueError("Connection setup cancelled.")
    c.approved = True
    ref = ""
    backend = None
    try:
        auth = choose("Credential storage (env / keyring / none)", "env" if env else "none")
        if auth == "env":
            c.key_env = choose("Environment variable name", env or "ARES_API_KEY")
            if not re.fullmatch("[A-Z][A-Z0-9_]*", c.key_env):
                raise ValueError("Invalid credential variable name")
        elif auth == "keyring":
            backend = native_ring()
            key = getpass.getpass("API key (hidden) > ").strip()
            if not key:
                raise ValueError("Empty API key")
            ref = (
                name
                + "-"
                + hashlib.sha256(c.endpoint.encode()).hexdigest()[:12]
                + "-"
                + uuid4().hex[:8]
            )
            backend.set_password("ares-agent", ref, key)
            c.keyring_ref = ref
        elif auth != "none":
            raise ValueError("Unknown credential storage")
        records = await (transport or Transport()).discover(c)
        print(f"Connected · {len(records)} models discovered")
        for i, (name, _) in enumerate(records[:80], 1):
            print(f"{i:3}  {name}")
        selected = choose("Model numbers or exact IDs, comma separated")
        entries = []
        for value in selected.split(","):
            value = value.strip()
            if value.isdecimal() and 1 <= int(value) <= len(records):
                name, window = records[int(value) - 1]
            else:
                name, window = value, dict(records).get(value)
            if not name:
                raise ValueError("Select at least one model")
            print(f"Registry metadata for {name}. Enter known limits and prices.")
            window = int(choose("Context window tokens", str(window or 8192)))
            default_output = records.output_limit(name, window) if isinstance(records, ModelCatalog) else min(2048, window // 4)
            output = int(choose("Maximum output per call", str(default_output)))
            quality = int(choose("Quality preference (1–5)", "3"))
            ip = choose("USD per million input tokens (blank if unknown)")
            op = choose("USD per million output tokens (blank if unknown)")
            caps = choose(
                "Enabled capabilities (space-separated: stream_usage json tools cache)"
            ).split()
            limit_param = (
                choose(
                    "Chat output-limit field",
                    "max_completion_tokens" if preset == "openai" else "max_tokens",
                )
                if protocol == "chat"
                else "max_tokens"
            )
            entries.append(
                Model(
                    c.name,
                    name,
                    window,
                    output,
                    float(ip) if ip else None,
                    float(op) if op else None,
                    quality,
                    capabilities=caps,
                    output_parameter=limit_param,
                )
            )
        cfg.connections.append(c)
        cfg.models.extend(entries)
        try:
            cfg.save(directory)
        except BaseException:
            cfg.connections.remove(c)
            for model in entries:
                cfg.models.remove(model)
            raise
        print("Saved connection and model registry.")
    except BaseException:
        if backend and ref:
            backend.delete_password("ares-agent", ref)
        raise


async def google_wizard(cfg, directory):
    backend = choose("Google model API (gemini / model-garden)", "gemini")
    if backend not in {"gemini", "model-garden"}:
        raise ValueError("Select gemini or model-garden")
    models = await setup_google(cfg, directory, openapi=backend == "model-garden")
    print("Connected Google Cloud for new projects: " + ", ".join(models))
