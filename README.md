# Warhammer · God of Hammer Thor

An autonomous AI coding agent (originally **Sharrowkin** by NARE Labs) with a
Next.js workspace UI on top of a Python / FastAPI cognitive backend.

The agent runs an explicit five-phase reasoning loop —
**Observe → Recall → Reason → Stabilize → Commit** — and ships file patches,
runs tests, queries the workspace, and streams live thinking back to the UI.

```
warhammergodofhammerthor/
├── backend/                 # Python FastAPI cognitive agent
│   └── backend/
│       ├── agent.py         # 5-phase agent loop (Observe / Recall / Reason / Stabilize / Commit)
│       ├── main.py          # FastAPI app, WebSocket /ws/agent, REST endpoints
│       ├── llm.py           # Gemini / Anthropic-compatible LLM client
│       ├── tools.py         # File ops, git diff, pytest, web search, terminal
│       ├── memory.py        # MemoryBridge over DSM / RLD
│       ├── personas/        # Personality system
│       ├── cognition/       # FieldScript cognitive core
│       ├── code_analysis/   # Semantic graph, dependency analyzer
│       ├── memory/          # DSM, RLD subsystems (vendored)
│       └── integrations/    # semanticgit, lazystandup (vendored)
└── frontend/                # Next.js 16 + React 19 workspace UI
    ├── app/                 # Routes: /chat /automations /personas /review /wiki /workflow /settings
    ├── components/          # chat shell, composer, diff viewer, terminal, sidebars
    └── styles/              # Tailwind v4 design tokens
```

---

## Quick start

### 1. Backend (FastAPI)

```bash
cd backend/backend
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env               # fill in GEMINI_API_KEY or ANTHROPIC_* values
uvicorn main:app --reload --port 8000
```

Health check: `curl http://127.0.0.1:8000/api/health`

### 2. Frontend (Next.js)

```bash
cd frontend
pnpm install                       # or: npm install
pnpm dev                           # http://localhost:3000
```

The frontend talks to the backend at `NEXT_PUBLIC_BACKEND_URL`
(defaults to `http://127.0.0.1:8000`). Set it in `frontend/.env.local` if
your backend lives elsewhere.

---

## Environment variables (backend)

| Variable                 | Required | Purpose                                       |
| ------------------------ | -------- | --------------------------------------------- |
| `GEMINI_API_KEY`         | one of   | Google Gemini API key                         |
| `ANTHROPIC_API_KEY`      | one of   | Anthropic API key (Claude-compatible)         |
| `ANTHROPIC_BASE_URL`     | optional | Override for Anthropic-compatible gateways    |
| `ANTHROPIC_AUTH_TOKEN`   | optional | Bearer for self-hosted gateways               |
| `ANTHROPIC_MODEL`        | optional | Default Anthropic model (e.g. `claude-sonnet-4.5`) |
| `WORKSPACE_PATH`         | optional | Default workspace directory the agent operates on (defaults to `$HOME`) |

Never commit `.env`. It is gitignored.

---

## Agent loop

```
┌──────────┐   ┌────────┐   ┌────────┐   ┌────────────┐   ┌────────┐
│ Observe  │ → │ Recall │ → │ Reason │ → │ Stabilize  │ → │ Commit │
└──────────┘   └────────┘   └────────┘   └────────────┘   └────────┘
   scan         memory      plan         apply + test       diff
   workspace    DSM/RLD     LLM          retry on failure   git
```

Each phase emits structured events over `ws://…/ws/agent` so the frontend
can render thinking, tool activity, phase progress, and proposed diffs in
real time.

---

## License

Internal project — see source for original authors.
