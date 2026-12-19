
<h1 align="center">ARES AGENT</h1>
<br></br> 

<p align="center">   <img src="./assets/ares.png" width="960" alt="Ares Agent banner"> </p>
<br></br> 

<p align="center">   <strong>A project-first, multi-model coding agent for your terminal.</strong> </p>

<p align="center">
  Coordinate specialist agents, route tasks across model providers, maintain project context, and review code changes through one terminal-based workflow.
</p>

<p align="center">   v0.10.4 · MIT License </p>

<p align="center">   <a href="#install">Install</a> ·   <a href="#why-ares">Features</a> ·   <a href="#connect-your-models">Models</a> ·   <a href="#commands">Commands</a> ·   <a href="#terminal-preview">Preview</a> </p>

## Why Ares?

Ares is designed around the development project rather than isolated prompts. It brings model selection, specialist roles, project memory, and change review together in one terminal interface.

- Adaptive model routing: Route tasks across approved model providers, use automatic model selection, or pin a specific model when needed.

- Specialist agents: Coordinate specialized roles for broader development tasks and inspect their assignments and dependencies.

- Persistent project context: Save missions, resume previous sessions, and recover work through checkpoints.

- Reviewable code changes: Inspect staged files and diffs. In the default review mode, overwrites and deletions require approval.

- Flexible model providers: Connect hosted models, Ollama, or custom OpenAI-compatible model servers.

- Developer-focused workflow: Work with skills, connected tools, terminal utilities, and project-specific context.

## New in v0.10.4 · Repairing staged files

Repair agents can now read the latest staged version of a file, even before it reaches your workspace. When enough context is available, Ares includes the file hash with the diff so the agent can submit a targeted patch on its first turn. Context events now count staged reads, disk reads and diffs separately.

## v0.10.3 · Live agent map

Press **F8** or type `/map` during a mission. Animated arrows follow task dependencies. Gold lines connect lead code builders to the project, and the center ring fills as agents finish. Work continues while you watch. An approval request brings you back to the editor.

![Six agents around the Nebula project with two builders running](assets/hive-map.png)

Click a worker or press **Tab** to highlight its handoffs and see its file or status in the center. **Space** restores the overview. **F8** or **Esc** returns to your draft.

<details>
<summary>See the compact 80 × 24 view with the architect selected</summary>

![Compact map highlighting the architect and its dependencies](assets/hive-map-small.png)

</details>

Both screenshots use simulated workers. Run `ares --demo`, submit a prompt and press **F8** to try it offline.

- **F7** hides or restores the sidebar.
- **Ctrl+P / Ctrl+N** browse recent prompts and restore your unfinished draft, including folded pastes.
- **Ctrl+Shift+P** opens the command palette.

## Install

Use **Python 3.11 or newer** and **Git**. These commands install Ares from source into a virtual environment. Activation adds `ares` to the current shell.

### Windows · PowerShell

```powershell
git clone https://github.com/Trevohack/Ares-Agent.git
cd Ares-Agent
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\ares.exe --demo
```

Run `.\.venv\Scripts\Activate.ps1` to use `ares` directly when your PowerShell policy allows activation. You can also keep using the full executable path.

### Linux and macOS · Bash or Zsh

```bash
git clone https://github.com/Trevohack/Ares-Agent.git
cd Ares-Agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
ares --demo
```

On Linux, install your distribution's Python `venv` package if `python3 -m venv` reports that it is missing.

## Connect your models

Use `/connect` for guided setup, or jump to `/connect codex`, `/connect google` or `/connect ollama`. Search a live catalog or choose a saved model offline. Use `/model auto` to restore team routing across approved providers.

Run `ares setup` and choose a provider, confirm the endpoint, and enter the number or exact ID of each model you want available.

Ares accepts an environment variable, a supported OS keyring, or an unauthenticated local endpoint.

Run `ares doctor` to inspect the setup and `ares models` to list registered models.

| Connection | Setup |
| --- | --- |
| ChatGPT via Codex | Install the [Codex CLI](https://developers.openai.com/codex/cli), then run `ares setup codex` to link a ChatGPT sign-in using the CLI. An OpenAI API key is unnecessary for this connection. |
| OpenAI, Anthropic, Gemini, Kimi | Choose `openai`, `anthropic`, `gemini`, or `kimi`. Their default environment variables are `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, and `MOONSHOT_API_KEY`. |
| Ollama or a custom model server | Choose `ollama`, `local`, or `custom`. Supply your OpenAI-compatible base URL, exact model ID, and context limit. |
| Other hosted providers | `ares setup` also lists DeepSeek, OpenRouter, Mistral, xAI, and Groq presets. |

Use `ares config --provider auto` to let new missions route across approved providers.

Inside Ares:

- `/models` opens the model picker.
- `/model provider/model only` only pins one model with local verification.
- `/model auto` restores adaptive routing.
- `/model ROLE provider/model` selects a model for a specific role.

## Start a project

Launch Ares with an existing parent workspace directory:

```bash
ares --workspace /path/to/workspace
```

Then:

1. Choose an existing parent directory with `--workspace`
2. Use `/project notes-app` to create a project folder inside the workspace.
3. Describe what you want to build and press Enter.
4. Use **F3** to inspect changes and **F4** to see assigned agents.
5. Use **F2** to reopen saved sessions.
6. Inspect staged changes and review modifications before applying them.

**Note:** Ares saves checkpoints as it works. Verified new files can be written automatically, while overwrites and deletions require approval in the default review mode.

## Skills and connected tools

- **Frontend skills** include [Impeccable](https://github.com/pbakaus/impeccable) for art direction and design review, plus the bundled Design Studio pack. Open `/plugins` or run `/plugins install impeccable`.
- **Connected tools** include read-only GitHub and Gmail through `/apps`. Ares asks before an agent reads connected data.
- **Terminal tools** include Tab completion, token estimates in the file picker, a live token waterfall, F5 checkpoint browsing, and PNG captures with `/png`.
- **Project continuity** includes autosaved drafts, checkpoint recovery, image references, and parallel builders for independent tasks.

## Commands

| Command | What it does |
| --- | --- |
| `/project <name>` · `/history` · `/resume [id]` | Create a workspace, find a saved mission, or continue it. |
| `/models` · `/models refresh <provider>` | Pick a model or refresh a provider's catalog. |
| `/model auto` · `/model <provider/model> only` | Route across a team as needed or pin one model. |
| `/status` · `/agents` · `/tasks` | Inspect mission state, model assignments, and dependencies. |
| `/files` · `/diff [file]` | Browse the workspace and inspect staged changes. |
| `/apply [file]` · `/undo [file]` | Review and apply changes or reverse changes made by Ares. |
| `/access review` · `/access full` | Choose when verified overwrites and deletions require approval. |
| `/stop` · `/retry [role]` · `/save` | Pause, retry a blocked step, or save a checkpoint. |
| `/memory [search]` · `/remember <note>` · `/btw <question>` | Inspect saved context, record a decision, or ask a project question. |
| `/museum [search]` · `/blocks` · `/rules` | Review past failures, repeated command candidates, and prompt-rule observations. |
| `/caveman` · `/ultracave` · `/usage` | Use shorter replies and inspect model usage. |
| `/plugins` · `/apps` | Manage skills and connected tools. |
| `/help [search]` | Search the complete command list. |

## Context and usage

[Hermes Agent](https://github.com/NousResearch/hermes-agent) covers general assistant workflows across chat, tools, and automation. Ares focuses on a project workspace. Its local router can send a small task to one efficient model, bring in specialist roles for broader work, and verify staged changes before applying them. Saved project context helps later turns pick up where the work stopped.

Ares handles common status queries and greetings locally.

Model calls carry task-specific context, compact repeated tool output, and keep full archived results available through `/recall`.

The optional [Caveman-inspired](https://github.com/JuliusBrussee/caveman) reply styles reduce unnecessary prose while preserving code, commands, paths, and diagnostics.

use `/usage` to distinguish local estimates from token counts reported by providers.


## Terminal preview

Screenshots from Ares 0.10.0 with an offline example workspace.

<p align="center">
  <a href="./assets/model-picker.png"><img src="./assets/model-picker.png" alt="Ares terminal with the model picker open" width="960"></a>
</p>
<p align="center"><em>Choose a model across providers or open a mission in team mode.</em></p>

<p align="center">
  <a href="./assets/workspace-review.png"><img src="./assets/workspace-review.png" alt="Ares terminal showing staged files, agent roles, and inline approval choices" width="960"></a>
</p>
<p align="center"><em>Inspect staged files and review an overwrite inside the terminal.</em></p>

## License

[MIT](./LICENSE).
