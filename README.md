<p align="center">
  <img src="static/icons/llamavoyage.svg" alt="LlamaVoyage" width="84">
</p>

<h1 align="center">LlamaVoyage</h1>

<p align="center">
  A lightweight, self-hosted AI workspace for local models, subscriptions, hands-free voice chat, agents, research, documents, email, notes, and calendar.
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#whats-different-in-llamavoyage">What's New</a> ·
  <a href="#features">Features</a> ·
  <a href="#security">Security</a> ·
  <a href="#license">License</a>
</p>

<p align="center">
  <img src="assets/branding/llamavoyage-preview.png" alt="LlamaVoyage interface">
</p>

---

> Built on [Odysseus](https://github.com/odysseus-dev/odysseus) (`AGPL-3.0-or-later`), tailored for local-first GPU/CPU setups, lightweight startup, and streamlined multi-provider workflows.

## What's Different in LlamaVoyage

- **Voyage UI & Theme** — Deep obsidian-violet `voyage` default theme (with the classic `odysseus` theme still selectable), refined sidebar, unified composer with bottom-pinned model picker, provider grouping (`Recent` capped at 3), and per-model thinking/reasoning effort controls.
- **Google Antigravity & ChatGPT Subscriptions** — Built-in PKCE OAuth flow for Google Antigravity alongside ChatGPT Subscription, OpenCode Zen, OpenAI, Anthropic, and local OpenAI-compatible endpoints (`llama.cpp`, `LiteLLM`, `vLLM`, `Ollama`), plus automatic Antigravity release/model catalog sync.
- **Hands-Free Voice Loop (STT + TTS)**
  - **Speech-to-Text:** Browser Web Speech API (Chrome/Edge), local `faster-whisper`, or any OpenAI-compatible `/v1/audio/transcriptions` endpoint (Groq, OpenAI, Speaches), with automatic Whisper silence-hallucination filtering.
  - **Text-to-Speech:** Built-in **Edge TTS** (free online neural voices, zero ML/GPU footprint), **Local GPU (Kokoro-82M)**, **Browser**, or any OpenAI-compatible `/v1/audio/speech` endpoint (e.g. CPU-only **Piper TTS** via `openedai-speech` / `speaches`, or OpenAI).
  - **Voice Loop:** Turn-based hands-free conversation with Web Audio API (`AnalyserNode`) silence auto-stop.
- **On-Demand Heavy Tools** — Heavy extensions like Playwright/MCP load lazily when needed so baseline RAM and startup stay lean.
- **Android Companion App** — Native Kotlin/Compose mobile client ([llamavoyage-android](https://github.com/DolbyDAX2/llamavoyage-android)) with Velvet Obsidian UI, multi-server profiles, username/password + 2FA login, live SSE chat, model picker, tool approvals, file/image uploads, Share Intent, voice input, authenticated image viewer, Unified Search, and in-app notification polling backed by [`docs/MOBILE_API.md`](docs/MOBILE_API.md).
- **Extended Workspace Modules** — Projects, Unified Search (`/api/search/all`), Side-threads, Source Control/Git panel, Unified Library, Brain/Markdown Vault, Automations/Activity, configurable Admin signup referral Q&A, and lightweight `httpx` v2 ChromaDB client (no `chromadb-client`/`orjson` SDK dependency).

## Quick Start

### Docker Compose

```bash
git clone https://github.com/DolbyDAX2/llamavoyage.git
cd llamavoyage
cp .env.example .env
# Set ODYSSEUS_ADMIN_PASSWORD in .env before first boot.
docker compose up -d --build
```

### Native (Python venv)

```bash
git clone https://github.com/DolbyDAX2/llamavoyage.git
cd llamavoyage
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
./venv/bin/uvicorn app:app --host 127.0.0.1 --port 7000
```

Open `http://127.0.0.1:7000` (or your reverse-proxied HTTPS domain — required by browsers for microphone access).

## Features

- **Chat + Agents** — Local and cloud models, tools, MCP, workspace files, skills, and memory.
- **Cookbook** — Hardware-aware model recommendations, downloads, and serving.
- **Deep Research** — Multi-step web research (SearXNG / web fetch) with source reading and report generation.
- **Compare** — Blind side-by-side model testing and synthesis.
- **Documents & Library** — Writing-first editor with AI edits, Markdown, HTML, CSV, and syntax highlighting.
- **Email** — IMAP/SMTP inbox with triage, tags, summaries, reminders, and reply drafts.
- **Notes, Tasks + Calendar** — Reminders, todos, scheduled agent tasks, and CalDAV sync.
- **Extras** — Gallery/image editor, themes, uploads, presets, sessions, Mobile API (`/api/mobile/*`), and 2FA.

## Security

LlamaVoyage is a self-hosted workspace with powerful local tools. Keep auth enabled, keep private data out of Git, and do not expose raw model/service ports publicly.

- Keep `AUTH_ENABLED=true` for any network-accessible deployment.
- Keep `LOCALHOST_BYPASS=false` outside local development.

## License & Acknowledgments

AGPL-3.0-or-later — see [LICENSE](LICENSE) and [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md).
Based on [odysseus-dev/odysseus](https://github.com/odysseus-dev/odysseus).
