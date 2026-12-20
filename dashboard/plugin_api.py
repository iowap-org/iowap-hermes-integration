"""IOWAP fleet backend for the Hermes desktop plugin (plugin id: iowap).

Mounted at /api/plugins/iowap/* inside the Hermes gateway process. The desktop
renderer reaches it via ctx.rest('/fleet') from plugin.js — see the SDK docs.

Design rules (see repo README):
- iowap-cli (from github.com/iowap-org/iowap-node — clone + `pip install -e .`;
  NOT on PyPI despite the earlier comment's claim) is the ONLY relay client
  here. It owns auth, token refresh and token files (~/.relay/*); this
  backend never reads tokens, never talks raw HTTP to the relay.
- iowap-cli is invoked with the global --json flag *before* the subcommand
  (root-level flag; `iowap-cli update check --json` fails with
  "unrecognized arguments" — same class of pitfall).
- iowap-cli resolution: `~/.relay/node.yaml` top-level `node_cli_path` pin
  (self-stamped by iowap-cli itself, T-226 / iowap-node 2.3.20+) → PATH →
  known venv locations. The pin read is strictly read-only; a stale pin
  falls through. tools/iowap-task mirrors the same chain.
- Run from HOME, not from an iowap checkout: a local `nodes/` package shadowing
  site-packages would silently run repo code instead of the installed wheel.
- Load values from CT nodes are cgroup/agent-scoped; `load_source` surfaces
  what the value actually means. Values >100 are forwarded as-is (server
  schema clamps/validates elsewhere; never fabricate a 100 here).

Additional endpoints (T-006):
- GET /activity  — capability-level view: providers, queue_depth (the honest
  fleet-wide "has work right now" signal; iowap-cli has no task list endpoint,
  so per-task activity on remote nodes is NOT observable from here), local
  daemon status, local node identity.
- GET /tasks     — status of tasks TRACKED BY THIS PLUGIN. Tracking is opt-in
  because iowap-cli can only fetch task results whose owner identity matches
  this node (server-side T-005g scoping on the result endpoint).
  Sources (v2): POST /tasks/submit (dashboard form), POST /tasks/track, and
  the session-side bridge tools/iowap-task (agent sessions) — all merge into
  the SAME flock-protected store (~/.hermes/plugin-data/iowap/
  task-track-iowap.json,
  {"ids": [...], "meta": {...}}). Owner-directed tasks (`--owner <node_id>`)
  stay unreadable from this node BY DESIGN; they are tracked as `delegated`
  rows (honest status "delegated" + note, 24h prune) instead of surfacing as
  fetch_errors on every reload. T-237 refresh model: ONE bulk `task list`
  subprocess per tick (status/updated_at/owner deltas); full task views are
  fetched once on terminal transitions or via the explicit detail route.
  Passthrough filters (T-268 server params): status (csv) → --status,
  sender → --submitted-by, since/until → --since/--until.
- GET /tasks/{task_id} — full task view (stages/artifacts/notes) for the
  explicit detail request (card expand), cached like task-result fetches: short
  TTL non-terminal, permanent terminal.
- POST /tasks/submit — submit a single-stage task (capability + JSON payload)
  and track it.
- POST /tasks/track — add an existing task_id to tracking; pass
  {"delegated": true} for owner-scoped tasks to skip the fetchability check.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter

try:  # hermes_constants exists when loaded inside the Hermes gateway; the
    # pytest suite imports this module standalone without that package.
    from hermes_constants import get_hermes_home
except ImportError:  # pragma: no cover — standalone test/import context
    def get_hermes_home():
        import os
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")

log = logging.getLogger("iowap.api")

router = APIRouter()

# ---------------------------------------------------------------------------
# Setup classification — is there an IOWAP setup on this host at all?
# ---------------------------------------------------------------------------

_SETUP_TTL = 60.0
_setup_cache: dict[str, tuple[float, dict]] = {}


def _check_setup(force: bool = False) -> dict:
    """Classify the desktop host's IOWAP readiness (cached 60s).

    The catalog ships this plugin to machines with no IOWAP installation at
    all: without this classification every UI surface degrades into
    subprocess error noise. readiness here = iowap-cli available AND a
    registered node state exists. Read-only checks, no subprocess spawn.
    """
    now = time.monotonic()
    cached = _setup_cache.get("v")
    if cached and not force and now - cached[0] < _SETUP_TTL:
        return cached[1]

    home = Path.home()
    # Resolution must not depend on the ambient PATH: node.yaml pin →
    # PATH → known install locations (see _find_node_cli / T-226).
    cli = _find_node_cli()

    state_path = home / ".relay" / "iowap-agent.json"
    has_state = state_path.is_file()

    reasons: list[str] = []
    if not cli:
        reasons.append(
            "iowap-cli not found on this host — install the node framework "
            "(https://github.com/iowap-org/iowap-node)"
        )
    if not has_state:
        reasons.append(
            "no registered node state (~/.relay/iowap-agent.json) — register "
            "against a relay with `iowap-cli node register` "
            "(https://github.com/iowap-org/iowap-node#quick-start)"
        )

    result = {
        "ready": bool(cli and has_state),
        "node_cli": cli,
        "node_state": has_state,
        "reasons": reasons,
        "repos": {
            "overview": "https://github.com/iowap-org/iowap",
            "node": "https://github.com/iowap-org/iowap-node",
            "relay": "https://github.com/iowap-org/iowap-server",
        },
    }
    _setup_cache["v"] = (now, result)
    return result

# ---------------------------------------------------------------------------
# iowap-cli discovery / execution
# ---------------------------------------------------------------------------

# Known install locations, probed at call time. The desktop-spawned gateway
# process does NOT inherit the login-shell PATH (desktop.log: "login-shell
# PATH resolution unavailable; keeping inherited PATH"), so shutil.which()
# alone finds nothing there — resolution must not depend on the ambient PATH.
# T-250 shim sunset (v0.6.3): the legacy node-cli console script is gone
# (iowap-node 2.3.43 removed the shims) — the known-locations list probes
# only the `iowap-cli` binary; the node.yaml pin stays the FIRST link and
# records the stamped iowap-cli path.
_NODE_CLI_CANDIDATES = (
    Path.home() / ".hermes/hermes-agent/venv/bin/iowap-cli",
    Path.home() / ".local/bin/iowap-cli",
    "/usr/local/bin/iowap-cli",
)


def _node_yaml_cli_pin() -> str | None:
    """Top-level ``node_cli_path`` from ``~/.relay/node.yaml`` (read-only).

    iowap-cli self-stamps its own absolute path there (T-226, iowap-node
    2.3.20) — the desktop-spawned gateway may inherit NO usable PATH and
    the known-candidate list cannot enumerate every install layout, so
    the stamp is the first link of the resolution chain. Only a column-0
    key counts (indented keys inside capability blocks never match); a
    missing/stale pin returns None and the chain falls through.
    """
    try:
        raw = (Path.home() / ".relay" / "node.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"^node_cli_path:(.*)$", raw, re.MULTILINE)
    if not m:
        return None
    value = m.group(1).strip().strip("'\"")
    return value or None


def _find_node_cli() -> str | None:
    """Locate iowap-cli: node.yaml pin → PATH → known install locations."""
    pin = _node_yaml_cli_pin()
    if pin:
        cand = Path(pin).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    found = shutil.which("iowap-cli")
    if found:
        return found
    for cand in _NODE_CLI_CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _resolve_node_cli() -> str:
    found = _find_node_cli()
    if found:
        return found
    return "iowap-cli"  # let create_subprocess_exec raise a clear error


async def _run_node_cli(args: list[str], timeout: float = 20.0, ok: tuple[int, ...] = (0,)) -> str:
    """Run iowap-cli --json <args>, return stdout (JSON text).

    `ok`: additional exit codes that still count as success with parseable
    output.
    """
    cmd = [_resolve_node_cli(), "--json", *args]
    env = dict(os.environ)
    # Guarantee the venv bin dir is visible to iowap-cli itself (e.g. for
    # sub-spawns), regardless of how empty the desktop-spawned PATH is.
    venv_bin = Path.home() / ".hermes/hermes-agent/venv/bin"
    vb = str(venv_bin)
    if os.path.isdir(vb) and vb not in env.get("PATH", ""):
        env["PATH"] = env.get("PATH", "") + os.pathsep + vb
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(Path.home()),  # never an iowap checkout (nodes/ shadow pitfall)
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        body, errb = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise TimeoutError(f"iowap-cli {' '.join(args)} timed out after {timeout}s")
    if proc.returncode not in ok:
        detail = (errb or body).decode("utf-8", "replace").strip()
        raise RuntimeError(f"iowap-cli exit {proc.returncode}: {detail[:300]}")
    return body.decode("utf-8", "replace")


def _unwrap_cli_envelope(payload: Any) -> Any:
    """Unwrap the iowap-cli v1 JSON envelope; pass legacy payloads through.

    The CLI answers ``--json`` with ``{"v": 1, "ok": true, "data": ...}`` or
    ``{"v": 1, "ok": false, "error": {"code", "message"}}``. Older CLI
    installs (pre-envelope) printed the raw payload — that passes through
    unchanged. A failure envelope collapses to the legacy-shaped
    ``{"ok": false, "error": message}`` dict callers already understand.
    """
    if (
        isinstance(payload, dict)
        and payload.get("v") == 1
        and "ok" in payload
        and ("data" in payload or "error" in payload)
    ):
        if payload.get("ok") is True:
            return payload.get("data")
        error = payload.get("error")
        if isinstance(error, dict):
            out: dict[str, Any] = {"ok": False, "error": str(error.get("message") or "")}
            if error.get("code"):
                out["error_code"] = error["code"]
            return out
        return {"ok": False, "error": str(error)}
    return payload


def _loads_json(raw: str) -> Any:
    return _unwrap_cli_envelope(json.loads(raw)) if raw.strip() else None


# ---------------------------------------------------------------------------
# Local daemon status — direct file read over BOTH pid files (T-250)
# ---------------------------------------------------------------------------

_RELAY_DIR = Path.home() / ".relay"
_SSE_PID_FILE = _RELAY_DIR / "node-daemon.pid"
_POLL_PID_FILE = _RELAY_DIR / "node-cli.pid"
_WORKER_STATUS_FILE = _RELAY_DIR / "worker_status.json"


def _pid_alive(pid_file: Path) -> int | None:
    """Return the pid iff the pid file exists AND its pid is alive, else None.

    Same liveness probe the node side uses (signal 0 — no signal delivered;
    EPERM from another user's process still means alive).
    """
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except PermissionError:
        return pid
    except OSError:
        return None
    return pid


def _local_daemon_status() -> dict:
    """Mode-aware daemon self-sight WITHOUT a subprocess (T-250).

    Replaces the old `node-cli daemon status` subprocess: that CLI surface
    no longer exists (iowap-cli carries no daemon code since iowap-node
    2.3.40 — every `node-cli daemon …` invocation is an argparse usage
    error, exit 2). Reads worker_status.json directly and probes BOTH
    daemon pid files exactly like the node's mode-aware status (poll first:
    mode poll wins when both pid files are alive — a state T-137b forbids
    in production, but the probe still reports it honestly).

    Same dict shape the old kv parser produced (desktop/plugin.js consumes
    running/heartbeat_status/tasks_completed), plus an additive `mode`
    ("sse" | "poll" | None).
    """
    poll_pid = _pid_alive(_POLL_PID_FILE)
    sse_pid = _pid_alive(_SSE_PID_FILE)
    running = poll_pid is not None or sse_pid is not None
    pid = poll_pid or sse_pid
    mode = "poll" if poll_pid is not None else ("sse" if sse_pid is not None else None)
    try:
        status = json.loads(_WORKER_STATUS_FILE.read_text(encoding="utf-8"))
        if not isinstance(status, dict):
            status = {}
    except (OSError, ValueError):
        status = {}
    completed = status.get("tasks_completed")
    failed = status.get("tasks_failed")
    return {
        "running": running,
        "pid": pid,
        "mode": mode,
        "active_profile": status.get("active_profile"),
        "last_heartbeat": status.get("last_heartbeat"),
        "heartbeat_status": status.get("heartbeat_status"),
        "tasks_completed": completed if isinstance(completed, int) else None,
        "tasks_failed": failed if isinstance(failed, int) else None,
    }


# ---------------------------------------------------------------------------
# Health: iowap-cli `server health` probe (T-178/T-007). iowap-cli stays the
# ONLY relay client — no httpx, no hand-parsed relay URL.
# ---------------------------------------------------------------------------

_health_state: dict[str, tuple[float, dict]] = {}
HEALTH_TTL = 30.0  # cache seconds; a subprocess probe every 30s is cheap
HEALTH_TIMEOUT = 15.0


async def _relay_health() -> dict:
    """Relay health via `iowap-cli --json server health` (T-178).

    iowap-cli owns relay-target resolution (relay_config.json pin, mDNS
    fallback) — this backend keeps nothing hand-parsed. The probe is
    unauthenticated; both outcomes are parseable JSON on stdout (ok=true
    with the health body, ok=false with an error string and exit 1), so
    ok=(0, 1) and the `ok` field decides. Never raises: failures come back
    as {"error": …} for the UI's unreachable state. No local URL fallback:
    on hosts without node state the setup gate short-circuits upstream
    (catalog review finding #2) — health never fabricates a target.
    """
    now = time.monotonic()
    cached = _health_state.get("v")
    if cached and now - cached[0] < HEALTH_TTL:
        return cached[1]

    data: dict
    try:
        raw = await _run_node_cli(
            ["server", "health"], timeout=HEALTH_TIMEOUT, ok=(0, 1)
        )
        parsed = _loads_json(raw)
    except Exception as exc:  # timeout, iowap-cli missing, exit not in (0, 1)
        data = {"error": f"{type(exc).__name__}: {exc}", "via": "node-cli"}
    else:
        if isinstance(parsed, dict) and parsed.get("ok"):
            data = {"ok": True, "via": "node-cli", "body": parsed}
        elif isinstance(parsed, dict) and parsed.get("error"):
            data = {"error": str(parsed["error"])[:120], "via": "node-cli"}
        else:
            data = {"error": "iowap-cli server health: unexpected output shape",
                    "via": "node-cli"}

    _health_state["v"] = (now, data)
    return data


# ---------------------------------------------------------------------------
# /fleet — the one endpoint the desktop frontend consumes
# ---------------------------------------------------------------------------

@dataclass
class NodeProbe:
    node_id: str
    name: str
    error: str | None = None
    result: dict | None = None


def _node_errors(errors: list[str]) -> list[str]:
    return errors


def _normalize_fields(schema: dict | None) -> dict[str, dict]:
    """Normalize a capability input schema to the dashboard field dialect.

    Two dialects exist on the fleet (T-202, live-verified 2026-10-07):
    - Relay-native: {"fields": {name: {name, type, required, description, …}}}
      — what most nodes emit (e.g. Node-23A).
    - JSON-Schema:  {"type": "object", "properties": {name: {type,
      description}}, "required": [...]} — what JSON-Schema-speaking nodes
      emit (e.g. Node-31B).

    The TaskForm reader (plugin.js "TaskForm") only understands the relay
    dialect, so JSON-Schema caps silently rendered an empty form. The server
    stays dumb per the dumb-server doctrine — this consumer-side normalizer
    maps the second dialect onto the first. Returns {} when the capability
    genuinely takes no input (e.g. mc.list.players).
    """
    if not isinstance(schema, dict):
        return {}
    fields = schema.get("fields")
    if isinstance(fields, dict):
        return {k: v for k, v in fields.items() if isinstance(v, dict)}
    props = schema.get("properties")
    if not isinstance(props, dict):
        return {}
    required = {
        r for r in (schema.get("required") or [])
        if isinstance(r, str)
    }
    out: dict[str, dict] = {}
    for name, defn in props.items():
        if not isinstance(defn, dict):
            defn = {}
        fdef: dict[str, Any] = {"name": name, "type": defn.get("type") or "string"}
        if name in required:
            fdef["required"] = True
        if isinstance(defn.get("description"), str) and defn["description"]:
            fdef["description"] = defn["description"]
        if defn.get("default") is not None:
            fdef["example"] = defn["default"]
        out[name] = fdef
    return out


@router.get("/fleet")
async def fleet() -> dict:
    """Full fleet snapshot: node list + capability map + relay health.

    Stages: node list (~1s, serial) then parallel per-node `node info` probes
    (each shells out to a fresh iowap-cli process; the daemon remains a separate
    process — a CLI probe never disturbs it). Never raises: errors are reported
    per source so the UI can keep rendering with warnings.
    """
    # --- setup gate: no IOWAP on this host → short-circuit with guidance -----
    setup = _check_setup()
    if not setup["ready"]:
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "backend": "node-cli",
            "setup": setup,
            "nodes": [],
            "capability_map": {},
            "health": None,
            "errors": [],
            "elapsed_ms": 0,
            "short_circuited": True,
        }

    started = time.monotonic()

    # --- source 1: node list (fast, single call) ------------------------------
    try:
        raw = await _run_node_cli(["node", "list"], timeout=25.0)
        nodes = _loads_json(raw) or []
        nodes = nodes if isinstance(nodes, list) else []
    except Exception as exc:
        log.warning("node list probe failed: %s: %s", type(exc).__name__, exc)
        nodes = []
    node_errors: list[str] = []
    if not nodes:
        node_errors.append("node list failed — see gateway log")

    # --- source 2: capability map (from the same server, single call) ---------
    try:
        raw = await _run_node_cli(["capabilities", "server"], timeout=25.0)
        caps_raw = _loads_json(raw) or []
        caps_raw = caps_raw if isinstance(caps_raw, list) else []
    except Exception as exc:
        log.warning("capabilities server probe failed: %s: %s", type(exc).__name__, exc)
        caps_raw = []
        cap_errors = ["capabilities map failed — see gateway log"]
    else:
        cap_errors = []

    by_id: dict[str, dict] = {}
    for entry in caps_raw:
        if not isinstance(entry, dict):
            continue
        for n in entry.get("nodes") or []:
            if isinstance(n, dict) and n.get("node_id"):
                by_id.setdefault(n["node_id"], {"caps": [], "avail": 0})
                by_id[n["node_id"]]["caps"].append(entry.get("name"))
                if n.get("available"):
                    by_id[n["node_id"]]["avail"] += 1

    # --- source 3: health probe (unauth, cached 30s) --------------------------
    health = await _relay_health()

    # --- source 4: per-node info — queue_depth, load_source, description ------
    # Only meaningful for role 'node'/'worker' entries with a daemon; service
    # roles (storage/flow-runner) and admin rows skip it. One round of
    # asyncio.gather, bounded by the CLI timeout.
    probes: dict[str, NodeProbe] = {}
    workerlike = [
        n for n in nodes
        if n.get("role") in ("node", "worker")
        and isinstance(n.get("node_id"), str)
    ]
    if workerlike:
        async def _probe(meta: dict, node_id: str) -> NodeProbe:
            p = NodeProbe(
                node_id=node_id,
                name=str(meta.get("node_name") or node_id),
            )
            try:
                raw = await _run_node_cli(["node", "info", node_id], timeout=15.0)
                p.result = _loads_json(raw) or {}
            except Exception as exc:
                p.error = f"{type(exc).__name__}: {str(exc)[:120]}"
            return p

        for p in await asyncio.gather(
            *(_probe(n, str(n["node_id"])) for n in workerlike)
        ):
            probes[p.node_id] = p

    # --- merge into the render shape ----------------------------------------
    merged_nodes = []
    for n in nodes:
        node_id = n.get("node_id") or n.get("node_name") or "?"
        cap_meta = by_id.get(node_id)
        p = probes.get(node_id)
        info = p.result if (p and isinstance(p.result, dict)) else {}
        merged_nodes.append({
            "node_id": node_id,
            "node_name": n.get("node_name"),
            "role": n.get("role", "node"),
            "status": n.get("status", "offline"),
            "load": n.get("load"),
            "load_source": (info.get("load_source") if isinstance(info.get("load_source"), str) else None),
            "queue_depth": (
                info.get("queue_depth", n.get("queue_depth"))
                if isinstance(info.get("queue_depth"), int)
                else n.get("queue_depth")
            ),
            "busy": bool(info.get("busy")) if "busy" in info else bool(n.get("busy")),
            "last_seen": n.get("last_seen"),
            "available": bool(n.get("available")),
            "capabilities": n.get("capabilities") or [],
            "cap_count": len(by_id.get(node_id, {}).get("caps", []) or (n.get("capabilities") or [])),
            "probe_error": (p.error if p else None),
        })

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "backend": "node-cli",
        "nodes": merged_nodes,
        "capability_map": {k: v["caps"] for k, v in by_id.items()},
        "health": health,
        "errors": node_errors + cap_errors + [
            p.error for p in probes.values() if p.error
        ],
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# /activity — capability-level "who has work right now" (best effort)
# ---------------------------------------------------------------------------

@router.get("/activity")
async def activity() -> dict:
    """Capability-level activity view.

    Per capability: provider nodes with available flag, queue_depth and load —
    the honest fleet-wide "busy right now" signal available WITHOUT a task list
    endpoint. Plus the local node's daemon status (daemon status is the only
    per-task self view: tasks_completed/failed/in-flight counters).
    """
    started = time.monotonic()
    errors: list[str] = []

    # --- setup gate: unconfigured host → guidance instead of probe noise -----
    setup = _check_setup()
    if not setup["ready"]:
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "capabilities": [],
            "local_node": None,
            "daemon": {},
            "tracked_count": 0,
            "errors": [],
            "setup": setup,
            "elapsed_ms": 0,
            "short_circuited": True,
        }

    # --- capability instances from the server -------------------------------
    try:
        raw = await _run_node_cli(["capabilities", "server"], timeout=25.0)
        caps_raw = _loads_json(raw) or []
        caps_raw = caps_raw if isinstance(caps_raw, list) else []
    except Exception as exc:
        errors.append(f"capabilities server: {type(exc).__name__}: {str(exc)[:150]}")
        caps_raw = []

    caps = []
    for entry in caps_raw:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        providers = []
        for n in entry.get("nodes") or []:
            if not isinstance(n, dict):
                continue
            providers.append({
                "node_id": n.get("node_id"),
                "node_name": n.get("node_name"),
                "available": bool(n.get("available")),
                "queue_depth": n.get("queue_depth") if isinstance(n.get("queue_depth"), int) else None,
                "load": n.get("load") if isinstance(n.get("load"), (int, float)) else None,
            })
        fields = (entry.get("input_schema") or {}).get("fields") if isinstance(entry.get("input_schema"), dict) else None
        cap_type = entry.get("type") or ""
        # Task-submit-worthy: standard submit path (capability:json stage).
        # 'native' caps are relay storage/admin ops — not submittable from here.
        selectable = cap_type in ("", "task", "ai", "tool", "workflow")
        # T-202: normalize BOTH schema dialects (relay-native "fields" and the
        # JSON-Schema dialect some nodes emit) to the TaskForm dialect.
        fields = _normalize_fields(entry.get("input_schema"))
        caps.append({
            "name": entry["name"],
            "type": entry.get("type"),
            "description": (entry.get("description") or "")[:220],
            "version": entry.get("version"),
            "selectable": selectable,
            "providers": providers,
            "provider_count": len(providers),
            "available": bool(entry.get("available")),
            "fields": fields if isinstance(fields, dict) else {},
            "result_path_hints": entry.get("result_path_hints"),
        })
    caps.sort(key=lambda c: (c["type"] or "", c["name"]))

    # --- local daemon status (self-sight counters + heartbeat) ---------------
    # T-250: direct read over worker_status.json + BOTH daemon pid files —
    # the `node-cli daemon status` subprocess is gone (iowap-cli carries no
    # daemon code since iowap-node 2.3.40; the invocation would be an
    # argparse usage error now). _pid_alive does the liveness probing, so
    # the running SSE daemon (node-daemon.pid) stays visible here.
    daemon: dict = {"running": None}
    try:
        daemon = _local_daemon_status()
    except Exception as exc:
        errors.append(f"daemon status: {type(exc).__name__}: {str(exc)[:150]}")

    # --- local node identity (read-only json file, no tokens) ----------------
    local_node = None
    home = Path.home()
    state_path = home / ".relay" / "iowap-agent.json"
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        local_node = {"node_id": meta.get("node_id"), "node_name": meta.get("node_name")}
    except Exception:
        local_node = None

    # Summarize "active" per capability: any provider with queue_depth > 0 or
    # (unknown queue) & available — flag as active_est where signals exist.
    for c in caps:
        with_signal = [p for p in c["providers"] if p["queue_depth"] is not None]
        c["active_est"] = any((p["queue_depth"] or 0) > 0 or p["load"] and p["load"] >= 90 for p in with_signal)
        c["queues_total"] = sum(p["queue_depth"] or 0 for p in with_signal)

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "capabilities": caps,
        "local_node": local_node,
        "daemon": daemon,
        # tracked task ids, newest first (the tasks endpoint keeps this fresh)
        "tracked_count": len(_tracked_list()),
        "errors": errors,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# /tasks — track tasks submitted (or pinned) from this plugin
# ---------------------------------------------------------------------------

_TASKS_TTL = 6 * 3600  # forget finished tasks after 6h
_tasks_state: dict[str, tuple[float, dict]] = {}  # task_id -> (last_fetch_ts, result)


_TRACK_FILE = (
    get_hermes_home() / "plugin-data" / "iowap" / "task-track-iowap.json"
)


@contextmanager
def _track_file_lock(exclusive: bool):
    """Open the track file under an flock (shared read / exclusive write).

    The store is shared with the session-side submit bridge
    (tools/iowap-task), which runs outside the gateway process and has no
    access to backend memory — the file IS the interface between them.
    """
    _TRACK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not _TRACK_FILE.exists():
        _TRACK_FILE.touch()
    fh = _TRACK_FILE.open("r+" if exclusive else "r", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fh
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _track_store_read() -> dict:
    """Read the track store: {"ids": [...], "meta": {task_id: {...}, …}}.

    Tolerates the legacy {"ids": [...]} layout (meta comes back empty) and
    returns an empty store for unreadable content.
    """
    try:
        with _track_file_lock(exclusive=False) as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return {"ids": [], "meta": {}}
    except Exception:
        log.warning("iowap track file unreadable, treating as empty: %s", _TRACK_FILE)
        return {"ids": [], "meta": {}}
    if not isinstance(raw, dict):
        return {"ids": [], "meta": {}}
    ids = [t for t in (raw.get("ids") or []) if isinstance(t, str)]
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    return {"ids": ids, "meta": meta}


_TRACK_META_MAX = 50  # tracking is capped to the newest 50 ids


def _track_store_merge(tid: str, meta: dict | None = None) -> bool:
    """Add/refresh one tracked id + meta under an exclusive flock.

    New ids go to the front; the store holds at most _TRACK_META_MAX ids
    (metadata of dropped ids is pruned with them). Returns True when the
    id was newly added.
    """
    with _track_file_lock(exclusive=True) as fh:
        try:
            raw = json.load(fh)
        except Exception:
            raw = {}
        ids = [t for t in (raw.get("ids") or []) if isinstance(t, str)]
        meta_map = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        added = tid not in ids
        if added:
            ids.insert(0, tid)
            ids = ids[:_TRACK_META_MAX]
        if meta:
            meta_map = {**meta_map, tid: {**meta_map.get(tid, {}), **meta}}
        live = set(ids)
        meta_map = {k: v for k, v in meta_map.items() if k in live}
        fh.seek(0)
        fh.truncate()
        json.dump({"ids": ids, "meta": meta_map}, fh)
        return added


def _track_store_write(ids: list[str], meta: dict | None = None) -> None:
    """Full rewrite under an exclusive flock (used by the prune path)."""
    with _track_file_lock(exclusive=True) as fh:
        fh.seek(0)
        fh.truncate()
        json.dump({"ids": ids, "meta": meta or {}}, fh)


def _tracked_list() -> list[str]:
    """Ids currently tracked — prunes finished/expired/delegated-stale rows."""
    store = _track_store_read()
    meta = store["meta"]
    now = time.monotonic()
    now_wall = time.time()  # meta.submitted_at is wall clock (survives restarts)
    keep = []
    for tid in store["ids"]:
        m = meta.get(tid) or {}
        if m.get("delegated"):
            # owner-scoped tasks are never fetchable from this node
            # (server-side T-005g scoping) — drop once older than a day
            try:
                stale = now_wall - float(m.get("submitted_at", 0)) > 24 * 3600
            except (TypeError, ValueError):
                stale = False
            if stale:
                meta.pop(tid, None)
                continue
        else:
            ent = _tasks_state.get(tid)
            if ent and now - ent[0] > _TASKS_TTL and ent[1].get("task", {}).get("status") in (
                "completed", "failed", "timed_out"
            ):
                meta.pop(tid, None)
                continue
            # Tombstones: no cached fetch at all (a task the relay 404s leaves
            # no _tasks_state entry, so the terminal-status prune above never
            # matches) and the row rotted past the same TTL — old relay tasks
            # would otherwise render "fetch_error" forever, feed the watcher's
            # longrun logic and bloat the /tasks list.
            # Rows with no usable submitted_at stay (conservative default).
            if not ent:
                try:
                    submitted = float(m.get("submitted_at") or 0)
                except (TypeError, ValueError):
                    submitted = 0.0
                if submitted > 0 and now_wall - submitted > _TASKS_TTL:
                    meta.pop(tid, None)
                    continue
        keep.append(tid)
    if len(keep) != len(store["ids"]) or meta != store["meta"]:
        _track_store_write(keep, meta)
    # evict stale cache entries the store no longer tracks — _tasks_state is
    # process-lifetime otherwise (full TaskViews leak until gateway restart)
    if set(_tasks_state) - set(keep):
        for dropped in set(_tasks_state) - set(keep):
            _tasks_state.pop(dropped, None)
    return keep


async def _fetch_task(task_id: str) -> dict:
    """Fetch ONE full task view via iowap-cli; caches within a short TTL.

    T-237: this is no longer the /tasks refresh path (that runs through
    `_bulk_status`) — it serves the explicit detail route and the one-time
    terminal-transition fetch only. Terminal snapshots stay cached forever
    ("never refetch terminal", unchanged pattern)."""
    now = time.monotonic()
    cached = _tasks_state.get(task_id)
    status = None
    if cached:
        status = cached[1].get("task", {}).get("status")
        # fresh enough for non-terminal, never refetch terminal
        if cached[0] and (now - cached[0] < 3.0 or status in ("completed", "failed", "timed_out")):
            return cached[1]
    raw = await _run_node_cli(["task", "result", task_id], timeout=15.0)
    data = _loads_json(raw)
    if not isinstance(data, dict) or "task" not in data:
        raise RuntimeError(f"unexpected task result shape for {task_id}")
    data["_full"] = True  # T-237 marker: this entry carries the full view
    _tasks_state[task_id] = (now, data)
    return data


# ---------------------------------------------------------------------------
# T-237 bulk status refresh — ONE `task list` subprocess per /tasks tick
# instead of one `task result` per tracked task (the poll fan-out).
# ---------------------------------------------------------------------------

# Bulk status filter. The server accepts pending/running/completed/failed/
# cancelled (api/v2/scheduler.py _LISTABLE_TASK_STATUSES; timed_out is NOT
# listable). The plan names pending,running; `cancelled` additionally rides
# the bulk query because its exclusion would either freeze a tracked
# cancelled task on its stale running/pending status forever or force a
# per-tick `task result` fallback — both worse than one extra status value.
_BULK_STATUSES = "pending,running,cancelled"

# A task row carrying one of these calls for the ONE-TIME full fetch
# (stages/artifacts/result previews). Terminal-cached tasks never re-fetch.
_TERMINAL_ALL = ("completed", "failed", "timed_out", "cancelled")


def _bulk_args(status: str | None, sender: str | None,
               since: str | None, until: str | None) -> list[str]:
    """Exact `task list` argv (T-268 server params, iowap-cli 2.3.37).

    status → --status (csv), sender → --submitted-by, since/until →
    --since/--until (ISO-8601; the relay maps them onto created_since/
    created_until). Values are plain argv elements of create_subprocess_exec
    (no shell) — the length caps are hygiene, not safety. Without params the
    argv is exactly the pre-T-237 default.
    """
    args = ["task", "list", "--status", (status or "").strip() or _BULK_STATUSES]
    if sender and sender.strip():
        args += ["--submitted-by", sender.strip()[:64]]
    if since and since.strip():
        args += ["--since", since.strip()[:128]]
    if until and until.strip():
        args += ["--until", until.strip()[:128]]
    return args


async def _bulk_status(args: list[str]) -> dict[str, dict]:
    """ONE subprocess: `iowap-cli --json task list …` → {task_id: row}.

    Raises on failure — the /tasks handler converts that into a single error
    line and serves cached rows instead of fanning out per-task fetches.
    """
    raw = await _run_node_cli(args, timeout=20.0)
    data = _loads_json(raw)
    rows = data.get("tasks") if isinstance(data, dict) else None
    if rows is None and isinstance(data, list):
        rows = data  # tolerate a future flat-row shape
    if not isinstance(rows, list):
        raise TypeError("unexpected task list shape")
    out: dict[str, dict] = {}
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("task_id"), str) and r["task_id"]:
            out[r["task_id"]] = r
    return out


def _list_row_task(row: dict) -> dict:
    """Project a scheduler list row onto the cached task-dict shape."""
    keys = ("task_id", "task_name", "status", "priority", "owner_node_id",
            "created_at", "updated_at", "completed_at", "submitted_by")
    return {k: row.get(k) for k in keys}


def _apply_row_delta(data: dict, row: dict) -> bool:
    """Merge status/updated_at/completed_at/owner deltas from a list row into
    a cached snapshot (full or synthetic). True when anything changed."""
    task = data.setdefault("task", {})
    changed = False
    for k in ("status", "updated_at", "completed_at", "owner_node_id"):
        v = row.get(k)
        if v is not None and task.get(k) != v:
            task[k] = v
            changed = True
    return changed


def _delegated_placeholder(tid: str, m: dict) -> dict:
    """Owner-scoped row we cannot render from this node (pre-T-237 shape)."""
    return {
        "task_id": tid,
        "name": m.get("name") or m.get("capability") or "delegated task",
        "status": "delegated",
        "capability": m.get("capability"),
        "owner_node_id": m.get("owner"),
        "delegated": True,
        "stages": [],
        "artifacts": [],
        "notes": [],
        "note": ("result not readable from this node — owner-scoped "
                 "(iowap-cli task result <id> on the owner, or ask the relay admin DB)"),
    }


def _meta_ridealong(summary: dict, m: dict) -> dict:
    """T-016/T-248 meta riding every rendered row regardless of fetch mode:
    the watcher composer target (session_id) and the first-sight freshness
    gate (submitted_at). delegated marks owner-directed rows."""
    if m.get("session_id"):
        summary["session_id"] = m["session_id"]
    if m.get("submitted_at") is not None:
        summary["submitted_at"] = m["submitted_at"]
    if m.get("delegated"):
        summary["delegated"] = True
    return summary


def _summarize_task(data: dict) -> dict:
    task = data.get("task") or {}
    stages = []
    for s in data.get("stages") or []:
        stages.append({
            "stage_id": s.get("stage_id"),
            "stage_name": s.get("stage_name"),
            "capability": s.get("capability"),
            "status": s.get("status"),
            "claimed_by": s.get("claimed_by"),
            "claimed_at": s.get("claimed_at"),
            "completed_at": s.get("completed_at"),
            "retry_count": s.get("retry_count"),
            # result: compact preview only; full text stays in task result
            "result_preview": _result_preview(s.get("result")),
        })
    return {
        "task_id": task.get("task_id"),
        "name": task.get("task_name"),
        "status": task.get("status"),
        "priority": task.get("priority"),
        "owner_node_id": task.get("owner_node_id"),
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "stages": stages,
        "artifacts": [
            {"id": a.get("artifact_id") or a.get("id"), "name": a.get("name"), "size": a.get("size")}
            for a in (data.get("artifacts") or []) if isinstance(a, dict)
        ],
        "notes": [
            {"node": n.get("node_id") or n.get("node_name"), "text": n.get("text"), "ts": n.get("ts") or n.get("created_at")}
            for n in (data.get("notes") or []) if isinstance(n, dict)
        ],
    }


def _result_preview(result: Any) -> str | None:
    """Compact preview of a stage result. Walks result_path_hints-style keys."""
    if result is None:
        return None
    # result is often {"status": ..., "result": {"answer": "..."}} — dig for the
    # first plausible text value without importing anything relay-specific.
    stack = [result]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, str) and cur.strip():
            return cur[:400]
        if isinstance(cur, dict):
            # prioritize common keys
            for k in ("answer", "result", "output", "text", "content", "stdout"):
                if k in cur:
                    stack.insert(0, cur[k])
                    break
            else:
                stack[:0] = [v for v in cur.values() if isinstance(v, (str, dict, list))]
        elif isinstance(cur, (list, tuple)):
            # lists (e.g. search results) previously fell through both branches
            # and were silently discarded — push their items instead
            stack[:0] = [x for x in cur if isinstance(x, (str, dict, list))][:3]
    # last resort for shapes the walk cannot textualize: compact JSON
    try:
        compact = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return compact[:400] if compact and compact != "null" else None
    except (TypeError, ValueError):
        return None


@router.get("/tasks")
async def tasks(
    status: str | None = None,
    sender: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """Status of all tracked tasks — never raises.

    T-237 refresh model: ONE `task list` subprocess per tick carries
    status/updated_at/owner deltas for non-terminal tracked tasks; the full
    `task result` view (stages/artifacts/notes) is fetched exactly once on a
    terminal transition and otherwise only by the explicit detail route
    (GET /tasks/{task_id}). Terminal tasks serve from the permanent cache.

    Passthrough filters (T-268 server params): status (csv) → --status,
    sender → --submitted-by, since/until → --since/--until. Without params
    the response shape and request are exactly the pre-T-237 default; with a
    filter active, an absent row means "filtered out" (no per-task fallback).
    """
    started = time.monotonic()
    ids = _tracked_list()
    store = _track_store_read()
    meta = store["meta"]
    errors: list[str] = []

    # --- setup gate: unconfigured host → guidance instead of probe noise -----
    setup = _check_setup()
    if not setup["ready"]:
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tasks": [],
            "errors": [],
            "setup": setup,
            "elapsed_ms": 0,
            "short_circuited": True,
        }

    custom_filter = any(
        isinstance(v, str) and v.strip() for v in (status, sender, since, until)
    )

    # --- refresh tick: ONE bulk subprocess -----------------------------------
    bulk_err: str | None = None
    rows: dict[str, dict] | None = None
    if ids:
        try:
            rows = await _bulk_status(_bulk_args(status, sender, since, until))
        except Exception as exc:  # noqa: BLE001 — never-raise handler contract
            bulk_err = f"task list: {type(exc).__name__}: {str(exc)[:150]}"
            errors.append(bulk_err)
            rows = None  # serve the cache; never fan out per-task fetches

    summaries: list[dict] = []
    for tid in ids:
        m = meta.get(tid) or {}
        row = rows.get(tid) if rows is not None else None
        cached = _tasks_state.get(tid)
        row_status = row.get("status") if isinstance(row, dict) else None
        cached_status = (
            (cached[1].get("task") or {}).get("status") if cached else None
        )

        fetch_full = False
        if row is not None and row_status in _TERMINAL_ALL and (
            cached is None or cached_status != row_status
            or not cached[1].get("_full")
        ):
            # terminal row (filter queries may return completed/failed):
            # fetch the full view once on the transition, then cache permanent
            fetch_full = True
        elif rows is not None and not custom_filter and row is None and (
            cached is None or cached_status not in _TERMINAL_ALL
        ):
            # default query returned no row for this id: resolve via exactly
            # ONE result fetch — a completed/failed/timed_out transition
            # (completed/failed leave the bulk window, timed_out is not even
            # listable) or a vanished task. T-227: delegated ids included —
            # the sender can read owner-directed results.
            fetch_full = True

        if fetch_full:
            try:
                data = await _fetch_task(tid)
                summary = _summarize_task(data)
                summary["stages_fetched"] = True
            except Exception as exc:  # noqa: BLE001 — never-raise contract
                if m.get("delegated"):
                    summary = _delegated_placeholder(tid, m)
                else:
                    errors.append(
                        f"{tid}: {type(exc).__name__}: {str(exc)[:150]}"
                    )
                    summary = {
                        "task_id": tid,
                        "status": "fetch_error",
                        "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                    }
        elif m.get("delegated") and row is None:
            # owner-scoped task with no bulk row (filtered out / list
            # unavailable / never fetchable from this node)
            summary = _delegated_placeholder(tid, m)
        elif cached is not None:
            # serve the cached snapshot, riding the row's deltas
            if row is not None:
                _apply_row_delta(cached[1], row)
            summary = _summarize_task(cached[1])
            summary["stages_fetched"] = bool(cached[1].get("_full"))
        elif row is not None:
            # synthesize the cache entry from the bulk row alone — stages/
            # artifacts only arrive via the detail route or a transition
            entry = {"task": _list_row_task(row), "stages": [], "artifacts": [], "notes": []}
            _tasks_state[tid] = (time.monotonic(), entry)
            summary = _summarize_task(entry)
            summary["stages_fetched"] = False
            if m.get("name"):
                summary["name"] = m["name"]
            if m.get("capability"):
                summary["capability"] = m["capability"]
        elif rows is None:
            # bulk failed with nothing cached — degrade honestly, no fetch
            summary = {
                "task_id": tid,
                "status": "fetch_error",
                "error": bulk_err or "task list unavailable",
            }
        else:
            # narrowed query filtered this id out — the row is simply omitted
            continue
        _meta_ridealong(summary, m)
        summaries.append(summary)

    order = {tid: i for i, tid in enumerate(ids)}
    summaries.sort(key=lambda s: order.get(s["task_id"], 999))
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tasks": summaries,
        "errors": errors,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


@router.get("/tasks/{task_id}")
async def task_detail(task_id: str) -> dict:
    """Full task view for an explicit detail request (T-237).

    The /tasks polling surface serves row-level refreshes only — stages,
    artifacts and result previews belong to the expanded card (frontend
    detail affordance) and terminal transitions. Caches exactly like
    `_fetch_task`: short TTL non-terminal, permanent terminal."""
    tid = (task_id or "").strip()
    if not tid or len(tid) > 64:
        return {"ok": False, "error": "invalid task_id"}
    store = _track_store_read()
    m = (store.get("meta") or {}).get(tid) or {}
    try:
        data = await _fetch_task(tid)
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
        }
    summary = _summarize_task(data)
    summary["stages_fetched"] = True
    _meta_ridealong(summary, m)
    return {"ok": True, "task": summary}


@router.post("/tasks/submit")
async def tasks_submit(payload: dict) -> dict:
    """Submit a single-stage task via iowap-cli and track it.

    Body: {"capability": str, "payload": object, "name"?: str,
           "priority"?: int 0-10, "owner"?: str node_id}
    argv-safe: capability is a single argv element, payload is passed as a
    compact JSON string — no shell interpolation anywhere.
    """
    capability = payload.get("capability")
    body = payload.get("payload")
    if not isinstance(capability, str) or not capability.strip():
        return {"ok": False, "error": "capability required"}
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return {"ok": False, "error": "payload must be a JSON object"}
    stage = f"{capability}:{json.dumps(body, separators=(',', ':'))}"
    args = ["task", "submit", "--stage", stage]
    name = payload.get("name")
    if isinstance(name, str) and name.strip():
        args += ["--name", name.strip()[:120]]
    priority = payload.get("priority")
    if isinstance(priority, int) and 0 <= priority <= 10:
        args += ["--priority", str(priority)]
    owner = payload.get("owner")
    if isinstance(owner, str) and owner.strip():
        args += ["--owner", owner.strip()[:32]]

    try:
        raw = await _run_node_cli(args, timeout=30.0)
        data = _loads_json(raw) or {}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    task_id = data.get("task_id")
    if isinstance(task_id, str) and task_id:
        _track_store_merge(task_id, {
            "capability": payload.get("capability"),
            "name": (name.strip()[:120] if isinstance(name, str) and name.strip() else None),
            "owner": owner.strip()[:32] if isinstance(owner, str) and owner.strip() else None,
            "delegated": bool(isinstance(owner, str) and owner.strip()),
            "submitted_at": time.time(),  # wall clock: survives gateway restarts
        })
    return {"ok": True, "task_id": task_id, "status": data.get("status"),
            "capability": data.get("capability")}


@router.post("/tasks/track")
async def tasks_track(payload: dict) -> dict:
    """Add an existing task_id to tracking. Body: {"task_id": str,
    "capability"/"name"/"owner": optional meta, "delegated": bool}.

    delegated=True skips the fetchability sanity check — owner-scoped tasks
    are intentionally unreadable from this node (server-side T-005g scoping).
    """
    tid = payload.get("task_id")
    if not isinstance(tid, str) or not tid.strip() or len(tid) > 64:
        return {"ok": False, "error": "task_id required"}
    tid = tid.strip()
    delegated = payload.get("delegated") is True
    if not delegated:
        try:
            await _fetch_task(tid)  # sanity: must be fetchable
        except Exception as exc:
            # maybe it became fetchable again / or it IS fetchable but stale
            return {"ok": False, "error": f"task not fetchable: {str(exc)[:200]}"}
    _track_store_merge(tid, {
        "capability": payload.get("capability"),
        "name": payload.get("name") if isinstance(payload.get("name"), str) else None,
        "owner": payload.get("owner") if isinstance(payload.get("owner"), str) else None,
        "delegated": delegated,
        "submitted_at": time.time(),
    })
    return {"ok": True, "task_id": tid}