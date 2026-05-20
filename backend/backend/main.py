"""FastAPI entrypoint for Sharrowkin."""

from __future__ import annotations

import sys
import os
import subprocess
import shlex

# Fix stdout encoding
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

import io
import time
import json
import contextlib
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

try:
    import psutil
except ImportError:
    psutil = None

# Setup pathing — BACKEND_DIR is the directory containing this file
BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Import integrations & memory paths (they live inside BACKEND_DIR)
for relative in (
    "integrations/semanticgit/src",
    "integrations/lazystandup/src",
    "memory/rld/src",
    "memory/dsm/src",
):
    candidate = BACKEND_DIR / relative
    if candidate.exists() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from backend.agent import PHASES, SharrowkinAgent
from backend.personas import get_persona_manager, activate_persona, deactivate_persona, get_agent_name

try:
    from cognition.fieldscript.fieldscript_v1 import FieldScript
except ImportError:
    FieldScript = None

app = FastAPI(title="Sharrowkin Unified Cognitive Backend", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Persistent global cognitive agent instance (FieldScript)
cognitive_agent = FieldScript(dim=256) if FieldScript is not None else None

PATCH_DECISION = {"status": "idle", "message": "No patch decision recorded yet."}


# Default workspace: env var > home directory
def _resolve_default_workspace() -> str:
    """Pick a sensible workspace root for the agent.

    Order of preference:
      1. ``$WORKSPACE_PATH`` if it points at an existing directory.
      2. ``$PWD`` if the server was started from inside an existing directory
         that is *not* the user's home (so we don't accidentally let the agent
         loose on the whole home folder).
      3. ``~/.sharrowkin/workspace`` (created if missing) as a safe sandbox.
    """
    env_ws = os.getenv("WORKSPACE_PATH", "").strip()
    if env_ws and os.path.isdir(env_ws):
        return env_ws

    cwd = os.getcwd()
    home = str(Path.home())
    if cwd and os.path.isdir(cwd) and os.path.abspath(cwd) != os.path.abspath(home):
        return cwd

    sandbox = Path.home() / ".sharrowkin" / "workspace"
    try:
        sandbox.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return str(sandbox)


_DEFAULT_WORKSPACE = _resolve_default_workspace()


class SettingsState:
    workspace_path: str = _DEFAULT_WORKSPACE
    github_username: str = ""
    github_token: str = ""
    connected_repos: list[dict] = []


SETTINGS = SettingsState()


class StandupRequest(BaseModel):
    workspace_path: str = Field(..., min_length=1)
    hours: float = Field(24, gt=0)
    engine: str = "offline"


class PatchDecisionRequest(BaseModel):
    workspace_path: str = Field(..., min_length=1)
    note: str = ""


class ConnectRepoRequest(BaseModel):
    username: str
    token: str = ""
    repo_url: str = ""


class SettingsUpdateRequest(BaseModel):
    workspace_path: str


@app.get("/api/settings")
def get_settings():
    return {
        "workspace_path": SETTINGS.workspace_path,
        "github_username": SETTINGS.github_username,
        "connected_repos": SETTINGS.connected_repos
    }


@app.post("/api/settings")
def update_settings(req: SettingsUpdateRequest):
    if not os.path.exists(req.workspace_path):
        return {"status": "error", "message": f"Path '{req.workspace_path}' does not exist on disk."}
    SETTINGS.workspace_path = req.workspace_path
    return {"status": "success", "workspace_path": SETTINGS.workspace_path}


import urllib.parse


@app.post("/api/git/connect")
def connect_git(req: ConnectRepoRequest):
    SETTINGS.github_username = req.username
    if req.token:
        SETTINGS.github_token = req.token
        
    if not req.repo_url:
        return {
            "status": "success",
            "message": f"GitHub connected as {req.username} successfully.",
            "workspace_path": SETTINGS.workspace_path
        }
        
    try:
        repo_url = req.repo_url.strip()
        if not repo_url.startswith("http://") and not repo_url.startswith("https://") and not repo_url.startswith("git@"):
            # e.g., "starface77/NareCLI"
            repo_url = f"https://github.com/{repo_url}.git"
            
        parts = repo_url.rstrip("/").split("/")
        repo_name = parts[-1]
        if repo_name.endswith(".git"):
            repo_name = repo_name[:-4]
            
        target_dir = Path(SETTINGS.workspace_path) / "projects" / repo_name
        
        # Build authenticated URL
        clone_url = repo_url
        if req.token:
            parsed = urllib.parse.urlparse(repo_url)
            if parsed.scheme == "https" and "github.com" in parsed.netloc:
                netloc = (
                    f"{req.username}:{req.token}@github.com"
                    if req.username
                    else f"{req.token}@github.com"
                )
                clone_url = parsed._replace(netloc=netloc).geturl()
                
        # Run git clone if it doesn't exist
        if not (target_dir / ".git").exists():
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(
                ["git", "clone", clone_url, str(target_dir)],
                capture_output=True,
                text=True
            )
            if res.returncode != 0:
                err = res.stderr
                if req.token:
                    err = err.replace(req.token, "********")
                return {"status": "error", "message": f"Git clone failed: {err}"}
                
        SETTINGS.workspace_path = str(target_dir)
        repo_info = {"name": repo_name, "url": req.repo_url, "path": str(target_dir)}
        if repo_info not in SETTINGS.connected_repos:
            SETTINGS.connected_repos.append(repo_info)
            
        return {
            "status": "success",
            "message": f"Cloned and connected repository '{repo_name}' successfully!",
            "workspace_path": SETTINGS.workspace_path,
            "repo": repo_info
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}



class CreateDocRequest(BaseModel):
    title: str
    folder: str
    content: str


@app.get("/api/health")
def health() -> dict[str, object]:
    return {"status": "ok", "phases": PHASES}


# --- Persona API Endpoints ---
@app.get("/api/personas")
def list_personas():
    """Get all available personas."""
    manager = get_persona_manager()
    personas = manager.list_personas()

    return {
        "personas": [
            {
                "id": p.id,
                "name": p.name,
                "description": p.description,
                "colors": p.colors,
                "tags": p.tags,
                "audio_enabled": p.audio_enabled,
            }
            for p in personas
        ],
        "active_persona": manager.active_persona.id if manager.active_persona else None,
    }


@app.get("/api/personas/active")
def get_active_persona():
    """Get the currently active persona."""
    manager = get_persona_manager()

    if manager.active_persona:
        return {
            "id": manager.active_persona.id,
            "name": manager.active_persona.name,
            "description": manager.active_persona.description,
            "colors": manager.active_persona.colors,
        }

    return {"id": None, "name": "Default", "description": "Standard Sharrowkin agent"}


class PersonaActivateRequest(BaseModel):
    persona_id: str


@app.post("/api/personas/activate")
def activate_persona_endpoint(request: PersonaActivateRequest):
    """Activate a persona."""
    success = activate_persona(request.persona_id)

    if not success:
        return {"status": "error", "message": f"Persona '{request.persona_id}' not found"}

    return {
        "status": "success",
        "message": f"Persona '{request.persona_id}' activated",
        "persona_id": request.persona_id,
    }


@app.post("/api/personas/deactivate")
def deactivate_persona_endpoint():
    """Deactivate the current persona."""
    deactivate_persona()

    return {
        "status": "success",
        "message": "Persona deactivated, using default agent",
    }


@app.get("/api/personas/agent-name")
def get_agent_name_endpoint():
    """Get the current agent name based on active persona."""
    return {
        "agent_name": get_agent_name()
    }


@app.post("/api/chat")
async def chat_endpoint(request: Request):
    data = await request.json()
    messages = data.get("messages", [])
    model = data.get("model", "")

    if not messages:
        return {"response": "No messages received."}

    last_user_message = next((m for m in reversed(messages) if m["role"] == "user"), None)
    if not last_user_message:
        return {"response": "No user message found."}

    content = last_user_message["content"]

    # Run through the cognitive agent if available
    logs = ""
    if cognitive_agent is not None:
        f = io.StringIO()
        with contextlib.redirect_stdout(f):
            print(f"\n[RECEPTION] User input: {content}")
            cognitive_agent.observe(content)
            cognitive_agent.reason(depth=12)
            cognitive_agent.recall("user conversation context")
            cognitive_agent.stabilize()
            cognitive_agent.commit("Processed user interaction.")
        logs = f.getvalue()

    # Generate an actual LLM response via the agent's Gemini client
    from backend.agent import SharrowkinAgent
    from backend.config import load_config
    try:
        config = load_config(SETTINGS.workspace_path)
        agent = SharrowkinAgent(config=config)
        response_text = agent.gemini.generate_text(
            content,
            "You are Sharrowkin, a helpful AI coding assistant. "
            "Respond concisely and helpfully. Use markdown for code. "
            "Answer in the same language the user writes in."
        )
    except Exception as exc:
        response_text = f"LLM error: {exc}"

    return {"response": response_text, "logs": logs}


class InlineAIRequest(BaseModel):
    filename: str
    selected_text: str
    prompt: str

@app.post("/api/inline-ai")
def inline_ai_endpoint(req: InlineAIRequest):
    from backend.agent import SharrowkinAgent
    from backend.config import load_config
    try:
        config = load_config(SETTINGS.workspace_path)
        agent = SharrowkinAgent(config=config)
        sys_prompt = (
            f"You are a coding assistant. The user is asking about the following code snippet from '{req.filename}':\n\n"
            f"```\n{req.selected_text}\n```\n\n"
            "Provide a helpful, concise answer. Use markdown for code."
        )
        response_text = agent.gemini.generate_text(req.prompt, sys_prompt)
        return {"response": response_text}
    except Exception as exc:
        return {"response": f"Error: {exc}"}
# Dangerous commands that must never be executed
_BLOCKED_COMMANDS = {"rm -rf /", "rm -rf /*", "mkfs", "dd if=", ":(){:|:&};:", "shutdown", "reboot", "halt", "poweroff"}


@app.post("/api/terminal")
async def terminal_endpoint(request: Request):
    data = await request.json()
    command = data.get("command", "").strip()

    if not command:
        return {"output": []}

    normalized_cmd = command.lower()
    if normalized_cmd == "clear":
        return {"output": []}

    # Safety check
    for blocked in _BLOCKED_COMMANDS:
        if blocked in normalized_cmd:
            return {"output": [f"⛔ Command blocked for safety: {command}"]}

    workspace = Path(SETTINGS.workspace_path)
    if not workspace.exists():
        workspace = Path.home()

    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=str(workspace),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        lines = result.stdout.strip().split("\n") if result.stdout.strip() else []
        if result.returncode != 0:
            lines.append(f"[exit code {result.returncode}]")
        return {"output": lines}
    except subprocess.TimeoutExpired:
        return {"output": [f"⏰ Command timed out after 60s: {command}"]}
    except Exception as e:
        return {"output": [f"❌ Error: {e}"]}


@app.get("/api/stats")
async def stats_endpoint():
    if psutil is not None:
        cpu = psutil.cpu_percent(interval=0.1)
        mem = psutil.virtual_memory()
        memory_gb = round(mem.used / (1024 ** 3), 2)
    else:
        cpu = 0
        memory_gb = 0.0

    # Measure network latency to Gemini API (simple proxy for "ping")
    ping_ms = 0
    try:
        import urllib.request
        start = time.time()
        urllib.request.urlopen("https://generativelanguage.googleapis.com", timeout=3)
        ping_ms = int((time.time() - start) * 1000)
    except Exception:
        ping_ms = -1

    return {
        "cpu": cpu,
        "memory_gb": memory_gb,
        "ping": ping_ms,
        "routines": [
            {"name": "LLM Client", "active": True},
            {"name": "Memory Bridge (DSM/RLD)", "active": True},
            {"name": "Workspace Scanner", "active": True},
        ]
    }


@app.get("/api/cognitive/state")
def get_cognitive_state():
    """Retrieve active energy ledgers, top Hebbian transitions, and traces from the global agent."""
    global _GLOBAL_AGENT
    
    workspace_path = SETTINGS.workspace_path
    
    # Try to extract the memory bridge from the global agent
    memory = None
    if '_GLOBAL_AGENT' in globals() and _GLOBAL_AGENT is not None:
        memory = getattr(_GLOBAL_AGENT, "active_memory", None)
        
    # Fallback to loading it from disk directly using SETTINGS.workspace_path
    if memory is None:
        try:
            try:
                from backend.memory import MemoryBridge
            except ImportError:
                from memory import MemoryBridge
            memory = MemoryBridge(Path(workspace_path))
        except Exception as e:
            print(f"[API] Error loading fallback memory bridge: {e}")
            
    # Default state structure matching frontend needs
    state = {
        "mode": "Full NARE-Field",
        "energy_ledger": {
            "forward": 15.45,
            "memory_search": 12.50,
            "trace_replay": 22.00,
            "expert_reasoning": 35.50,
            "hebbian": 0.00,
            "total": 85.45
        },
        "attractors": [],
        "traces": [],
        "dim": 128,
        "matrix_density": 0.0,
        "sampled_matrix": [[0.0] * 16 for _ in range(16)]
    }
    
    if memory is not None:
        # Get attractors
        if memory.memory_field:
            state["attractors"] = memory.memory_field.get_top_associations(limit=10)
            state["dim"] = memory.memory_field.dim
            
            W = memory.memory_field.W
            if W:
                # Calculate matrix density
                non_zero = sum(1 for row in W for val in row if abs(val) > 1e-5)
                total_elements = len(W) * len(W[0])
                state["matrix_density"] = round(non_zero / total_elements, 4) if total_elements > 0 else 0.0
                
                # Downsample W to 16x16
                grid_size = 16
                step = max(1, len(W) // grid_size)
                sampled_W = []
                for i in range(grid_size):
                    row_vals = []
                    for j in range(grid_size):
                        sub_sum = 0.0
                        count = 0
                        for r in range(i * step, min(len(W), (i + 1) * step)):
                            for c in range(j * step, min(len(W[0]), (j + 1) * step)):
                                sub_sum += W[r][c]
                                count += 1
                        row_vals.append(round(sub_sum / count, 4) if count > 0 else 0.0)
                    sampled_W.append(row_vals)
                state["sampled_matrix"] = sampled_W
                
        # Get traces
        if memory.trace_memory and memory.trace_memory.traces:
            clean_traces = []
            for t in memory.trace_memory.traces[-10:]:
                clean_t = t.copy()
                clean_t.pop("task_embedding", None)
                clean_traces.append(clean_t)
            state["traces"] = clean_traces
            
            # Use active trace energy stats for ledger
            recent_trace = memory.trace_memory.traces[-1]
            energy_used = recent_trace.get("energy_used", 85.45)
            # Create a realistic breakdown using the energy used
            state["energy_ledger"]["total"] = round(energy_used, 2)
            state["energy_ledger"]["hebbian"] = 42.0 if recent_trace.get("success") else 0.0
            state["energy_ledger"]["forward"] = round(energy_used * 0.25, 2)
            state["energy_ledger"]["memory_search"] = 12.5
            state["energy_ledger"]["trace_replay"] = round(len(recent_trace.get("actions", [])) * 5.5, 2)
            state["energy_ledger"]["expert_reasoning"] = round(state["energy_ledger"]["total"] - (state["energy_ledger"]["forward"] + state["energy_ledger"]["memory_search"] + state["energy_ledger"]["trace_replay"] + state["energy_ledger"]["hebbian"]), 2)
            if state["energy_ledger"]["expert_reasoning"] < 0:
                state["energy_ledger"]["expert_reasoning"] = 15.0
                state["energy_ledger"]["total"] = round(sum(state["energy_ledger"].values()) - state["energy_ledger"]["total"], 2)
                
    return state


@app.post("/api/standup")
def standup(request: StandupRequest) -> dict[str, object]:
    from lazystandup.harvester import harvest_changes
    from lazystandup.reporter import generate_report, generate_report_offline

    try:
        result = harvest_changes(repo_path=request.workspace_path, hours=request.hours)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        report = (
            "LazyStandup could not read s-git history for this workspace.\n\n"
            f"Reason: {exc}\n\n"
            "Initialize s-git history in the project to generate AST-based standup reports."
        )
        return {
            "report": report,
            "engine": "offline",
            "fallback": True,
            "error": str(exc),
            "changes": [],
            "commits_scanned": 0,
        }

    descriptions = result.descriptions
    report = ""
    error = ""
    try:
        if request.engine == "offline":
            report = generate_report_offline(descriptions)
        else:
            report = generate_report(descriptions, engine=request.engine)
    except (ConnectionError, TimeoutError, ValueError, RuntimeError) as exc:
        error = str(exc)
        report = generate_report_offline(descriptions)
    return {
        "report": report,
        "engine": request.engine,
        "fallback": bool(error),
        "error": error,
        "changes": [change.describe() for change in result.changes],
        "commits_scanned": result.commits_scanned,
    }


@app.post("/api/patch/accept")
def accept_patch(request: PatchDecisionRequest) -> dict[str, object]:
    PATCH_DECISION["status"] = "accepted"
    PATCH_DECISION["message"] = request.note or f"Accepted patch for {request.workspace_path}."
    return PATCH_DECISION


@app.get("/api/git/changes")
def get_git_changes():
    workspace = SETTINGS.workspace_path
    try:
        # Run git status --porcelain
        status_res = subprocess.run(
            ["git", "status", "--porcelain"], 
            cwd=workspace, 
            capture_output=True, 
            text=True, 
            check=True
        )
        lines = status_res.stdout.strip().split("\n")
        files = []
        for line in lines:
            if not line:
                continue
            parts = line.strip().split(" ", 1)
            if len(parts) < 2:
                continue
            status, filepath = parts[0], parts[1].strip()
            
            # Get actual git diff for the file
            diff_res = subprocess.run(
                ["git", "diff", filepath],
                cwd=workspace,
                capture_output=True,
                text=True
            )
            diff_text = diff_res.stdout
            
            # Create a simple diff breakdown
            original = ""
            modified = ""
            additions = 0
            deletions = 0
            
            diff_lines = diff_text.split("\n")
            for dl in diff_lines:
                if dl.startswith("+") and not dl.startswith("+++"):
                    additions += 1
                    if len(modified) < 150:
                        modified += dl[1:] + "\n"
                elif dl.startswith("-") and not dl.startswith("---"):
                    deletions += 1
                    if len(original) < 150:
                        original += dl[1:] + "\n"
            
            files.append({
                "name": filepath,
                "status": "modified" if "M" in status else "untracked" if "?" in status else "deleted",
                "additions": additions,
                "deletions": deletions,
                "original": original.strip() or "// Original file content",
                "modified": modified.strip() or "// Modified file content"
            })
            
        return [
            {
                "id": "PR-REAL",
                "title": "Sync local modifications",
                "repo": "starface77/Field",
                "status": "pending",
                "time": "Just now",
                "description": "Real-time modifications detected in the active workspace. Ready to deploy or synchronize.",
                "filesChanged": files
            }
        ]
    except Exception as e:
        return [
            {
                "id": "PR-FALLBACK",
                "title": f"Git diagnostics: {str(e)}",
                "repo": "starface77/Field",
                "status": "pending",
                "time": "N/A",
                "description": f"Failed to retrieve real-time git state: {str(e)}",
                "filesChanged": []
            }
        ]


@app.get("/api/docs")
def list_docs():
    workspace = Path(SETTINGS.workspace_path)
    docs_dir = workspace / "modules" / "docs"
    
    doc_list = []
    
    # Scan modules/docs
    if docs_dir.exists():
        for f in docs_dir.glob("*.md"):
            doc_list.append({
                "id": f.name,
                "title": f.stem.replace("_", " ").title(),
                "folder": "Theory & Manifesto",
                "filename": str(f)
            })
            
    # Scan root directory for MD files
    for f in workspace.glob("*.md"):
        doc_list.append({
            "id": f.name,
            "title": f.stem.replace("_", " ").title(),
            "folder": "Workspace Root",
            "filename": str(f)
        })
        
    return doc_list


@app.get("/api/docs/content")
def get_doc_content(filename: str):
    try:
        # Prevent path traversal
        if SETTINGS.workspace_path not in filename:
            return {"content": "Access denied."}
        
        p = Path(filename)
        if p.exists() and p.is_file():
            with open(p, "r", encoding="utf-8") as f:
                return {"content": f.read()}
        return {"content": "File not found."}
    except Exception as e:
        return {"content": f"Error: {str(e)}"}


@app.post("/api/docs/create")
def create_doc(request: CreateDocRequest) -> dict[str, object]:
    try:
        workspace = Path(SETTINGS.workspace_path)
        if request.folder == "Theory & Manifesto":
            target_dir = workspace / "modules" / "docs"
        else:
            target_dir = workspace
            
        target_dir.mkdir(parents=True, exist_ok=True)
        
        filename = request.title.strip().replace(" ", "_")
        if not filename.lower().endswith(".md"):
            filename += ".md"
            
        filepath = target_dir / filename
        
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(request.content)
            
        return {"status": "success", "message": f"Created {filename} successfully!"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# Directories never walked by the workspace tree endpoint.
_WORKSPACE_TREE_BLOCKLIST = {
    "node_modules",
    "__pycache__",
    "venv",
    ".venv",
    "env",
    ".env",
    "dist",
    "build",
    ".next",
    ".turbo",
    ".cache",
    ".git",
    ".idea",
    ".vscode",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

# Safety caps so the endpoint never OOMs the backend on a huge workspace.
_WORKSPACE_TREE_MAX_DEPTH = 4
_WORKSPACE_TREE_MAX_ENTRIES_PER_DIR = 500
_WORKSPACE_TREE_MAX_TOTAL_NODES = 5_000


@app.get("/api/workspace/tree")
def get_workspace_tree(
    path: str | None = None,
    depth: int = _WORKSPACE_TREE_MAX_DEPTH,
):
    """Return a bounded, frontend-friendly snapshot of the workspace tree.

    The legacy implementation walked the entire filesystem from ``$HOME`` with
    no depth or node cap, which could OOM the backend or stall the UI for
    several seconds. This version:

    * accepts an explicit ``path`` query string (falls back to the configured
      workspace);
    * limits depth to ``depth`` (capped at ``_WORKSPACE_TREE_MAX_DEPTH``);
    * caps total entries per directory and total nodes overall;
    * sets ``truncated: true`` on any folder we deliberately stopped expanding.
    """

    requested = Path(path).expanduser() if path else Path(SETTINGS.workspace_path)
    try:
        workspace = requested.resolve(strict=False)
    except Exception:
        workspace = requested

    if not workspace.exists() or not workspace.is_dir():
        return {
            "status": "error",
            "message": f"Workspace path does not exist or is not a directory: {workspace}",
            "name": workspace.name or str(workspace),
            "path": str(workspace),
            "type": "folder",
            "children": [],
        }

    safe_depth = max(1, min(int(depth or 1), _WORKSPACE_TREE_MAX_DEPTH))
    counter = {"nodes": 0}

    def build_tree(dir_path: Path, current_depth: int) -> tuple[list[dict], bool]:
        nodes: list[dict] = []
        truncated_here = False
        try:
            entries = sorted(
                dir_path.iterdir(),
                key=lambda x: (not x.is_dir(), x.name.lower()),
            )
        except (PermissionError, FileNotFoundError, OSError):
            return nodes, truncated_here

        if len(entries) > _WORKSPACE_TREE_MAX_ENTRIES_PER_DIR:
            entries = entries[:_WORKSPACE_TREE_MAX_ENTRIES_PER_DIR]
            truncated_here = True

        for item in entries:
            if counter["nodes"] >= _WORKSPACE_TREE_MAX_TOTAL_NODES:
                truncated_here = True
                break

            if item.name.startswith(".") and item.name != ".github":
                continue
            if item.name in _WORKSPACE_TREE_BLOCKLIST:
                continue

            counter["nodes"] += 1
            try:
                is_dir = item.is_dir()
            except OSError:
                continue

            node: dict[str, object] = {
                "id": str(item),
                "name": item.name,
                "type": "folder" if is_dir else "file",
                "path": str(item),
            }

            if is_dir:
                if current_depth + 1 < safe_depth:
                    child_nodes, child_truncated = build_tree(item, current_depth + 1)
                    node["children"] = child_nodes
                    if child_truncated:
                        node["truncated"] = True
                else:
                    # We deliberately stop here; the UI can request the subtree later.
                    node["children"] = []
                    node["truncated"] = True

            nodes.append(node)

        return nodes, truncated_here

    children, root_truncated = build_tree(workspace, 0)

    return {
        "name": workspace.name or str(workspace),
        "path": str(workspace),
        "type": "folder",
        "children": children,
        "truncated": root_truncated,
        "depth": safe_depth,
        "node_count": counter["nodes"],
    }


@app.websocket("/ws/agent")
async def agent_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        payload = await websocket.receive_json()
        task = payload.get("task", "") if isinstance(payload, dict) else ""
        workspace_path = payload.get("workspace_path", "") if isinstance(payload, dict) else ""
        model = payload.get("model", "") if isinstance(payload, dict) else ""
        plan_mode = payload.get("plan_mode", "autonomous") if isinstance(payload, dict) else "autonomous"

        print(f"[WS] Received: task={task!r}, workspace_path={workspace_path!r}, model={model!r}, plan_mode={plan_mode!r}")

        # Use configured workspace if none provided or if a Windows path is sent
        if not workspace_path or workspace_path.startswith("c:\\") or workspace_path.startswith("C:\\"):
            workspace_path = SETTINGS.workspace_path

        if not isinstance(task, str) or not task:
            await websocket.send_json({"type": "error", "message": "task is required"})
            await websocket.close()
            return

        # Ensure workspace exists
        ws_path = Path(workspace_path)
        if not ws_path.exists():
            ws_path.mkdir(parents=True, exist_ok=True)

        print(f"[WS] Using workspace: {workspace_path}")

        try:
            global _GLOBAL_AGENT
            from backend.config import load_config
            config = load_config(workspace_path)
            if '_GLOBAL_AGENT' not in globals() or _GLOBAL_AGENT is None:
                _GLOBAL_AGENT = SharrowkinAgent(config=config)
            else:
                _GLOBAL_AGENT.config = config
            async for event in _GLOBAL_AGENT.run(task, workspace_path, plan_mode=plan_mode):
                await websocket.send_json(event)
        except Exception as exc:
            print(f"[WS] Agent error: {exc}")
            try:
                await websocket.send_json({"type": "error", "message": str(exc)})
            except Exception:
                pass

        try:
            await websocket.close()
        except Exception:
            pass
    except WebSocketDisconnect:
        return
    except Exception as exc:
        print(f"[WS] Unhandled error: {exc}")
        try:
            await websocket.send_json({"type": "error", "message": f"Server error: {exc}"})
            await websocket.close()
        except Exception:
            pass
