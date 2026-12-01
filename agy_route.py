#!/usr/bin/env python3
"""agy-route: Orchestrator-first quota & complexity router for Antigravity CLI.

Implements SRS-AGY-ROUTE-001 v1.0.

Installed as an executable named ``agy`` ahead of the real binary in $PATH
(e.g. ``~/bin/agy -> agy_route.py``). On every invocation it:

  1. bypasses routing for explicit ``--model`` / help / version / management
     subcommands (FR-3),
  2. classifies the task into low / medium / high (FR-9..FR-13),
  3. reads quota telemetry from ``~/.cache/agy-route/quota.json`` (written by
     the passive ``--statusline`` hook, FR-5) or probes ``agy -p /usage``
     on a cold start (FR-7),
  4. picks the first (model, bucket, effort) candidate with capacity
     (FR-14/FR-15), and
  5. replaces itself with the real ``agy`` via ``os.execv`` (FR-4), or, in
     headless ``-p`` mode, supervises the run to fail over once on a 429
     (FR-17).

Standard library only (NFR-2). All diagnostics go to stderr (NFR-3).

Wrapper-only commands (never forwarded to agy):
  agy --statusline            statusline hook (reads agy's JSON on stdin)
  agy --route-status [--probe] show quota state, pacing, and per-tier routing
  agy --route-stats [--hours N] [--all] [--json]
                              show recent model/pool/task usage distribution
  agy --route-rebalance [--dry-run] [--no-prune] [--no-probe]
                              query models + remaining quota and update config.json
  agy --route-classify TEXT   show complexity tier and task category for a prompt
  agy --route-probe           run the /usage probe and show raw + parsed output
  agy --route-install [--bin-dir DIR] [--force]
  agy --route-version

Environment:
  AGY_ROUTE_CONFIG     override config path
  AGY_ROUTE_CACHE_DIR  override cache directory
  AGY_ROUTE_DISABLE=1  pass everything straight through to the real agy
  AGY_ROUTE_DRY_RUN=1  print the routed command (JSON, stderr) instead of running it
  AGY_ROUTE_QUIET=1    suppress the [agy-route] diagnostic line
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time


class _LazyRe:
    """Compile-on-first-use regex: keeps warm start-up latency low (NFR-1)."""

    __slots__ = ("_args", "_rx")

    def __init__(self, pattern: str, flags: int = 0) -> None:
        self._args, self._rx = (pattern, flags), None

    def _get(self) -> "re.Pattern":
        if self._rx is None:
            self._rx = re.compile(*self._args)
        return self._rx

    def __getattr__(self, name):
        return getattr(self._get(), name)

VERSION = "1.1.0"
TAG = "[agy-route]"
TIERS = ("low", "medium", "high")
BUCKETS = ("gemini", "3p")
TASK_TYPES = ("architecture", "security", "debug", "coding", "review", "research", "quick", "general")
TASK_ALIASES = {
    "arch": "architecture",
    "architecture": "architecture",
    "sec": "security",
    "security": "security",
    "dbg": "debug",
    "debug": "debug",
    "code": "coding",
    "coding": "coding",
    "dev": "coding",
    "rev": "review",
    "review": "review",
    "res": "research",
    "research": "research",
    "docs": "research",
    "quick": "quick",
    "ops": "quick",
    "general": "general",
}

# --------------------------------------------------------------------------
# Configuration (SRS §4.1)
# --------------------------------------------------------------------------

DEFAULT_CONFIG: dict = {
    "real_agy_path": "~/.local/bin/agy",
    "cache_ttl_seconds": 300,
    "probe_timeout_seconds": 4,
    "models_timeout_seconds": 15,
    "quota_error_cooldown_seconds": 900,
    "min_5h_pct": 2.0,
    "min_weekly_pct": 2.0,
    "chain_statusline_cmd": "",
    "chain_statusline_timeout_seconds": 2,
    "classifier": {
        "interactive_default_tier": "medium",
        "git_dirty_file_threshold": 5,
        "ollama_enabled": False,
        "ollama_url": "http://127.0.0.1:11434/api/generate",
        "ollama_model": "qwen2.5:1.5b",
        "ollama_timeout_ms": 400,
    },
    "routing": {
        "strategy": "balanced",           # "balanced" | "priority" (strict sequential)
        "rebalance_below_pct": 35.0,      # start shifting load away when bucket drops below this %
        "rebalance_spread_pct": 25.0,     # pool spread threshold for rebalancing
        "reserve_for_high_pct": 15.0,     # preserve remaining % for high-tier when another pool is healthy
        "pace_weight": 1.0,               # weight of reset-window pace & quota headroom
        "affinity_weight": 1.0,           # weight of task-category affinity
        "usage_balance_weight": 1.0,      # weight of recent-usage share balancing
        "balance_window_hours": 24,       # lookback window for usage distribution
        "cooldown_scope": "auto",         # "auto" | "model" | "bucket"
        "model_cooldown_seconds": 600,    # per-model cooldown duration on 429
        "max_failover_retries": 1,        # headless 429 retries (1 = SRS FR-17)
        "sticky_resume": True,            # preserve model & KV cache on -c/--continue/-r/--resume/--conversation
        "idle_resume_warn_minutes": 60,   # warn when resuming a session idle >= N min (0 to disable)
        "auto_compact_on_switch": False,  # opt-in: run /compact before switching models on a resumed session
        "compact_timeout_seconds": 30,    # timeout for pre-switch /compact
        "task_preferences": {},           # optional {task_type: {"buckets": [...], "models": [...]}}
    },
    "tiers": {
        "low": [
            {"model": "Gemini 4 Hydrogen", "bucket": "gemini", "effort": "low"},
            {"model": "Claude Sonnet 5.5", "bucket": "3p", "effort": "low"},
        ],
        "medium": [
            {"model": "Orchestrator (Carbon)", "bucket": "gemini", "effort": "medium"},
            {"model": "Claude Sonnet 5.5", "bucket": "3p", "effort": "medium"},
        ],
        "high": [
            {"model": "Orchestrator (Neon)", "bucket": "gemini", "effort": "high"},
            {"model": "Claude Opus 5.5", "bucket": "3p", "effort": "high"},
            {"model": "Claude Sonnet 5.5", "bucket": "3p", "effort": "high"},
        ],
    },
    # FR-3 non-inference subcommands. The first eight are mandated by the SRS;
    # the rest are additional non-inference subcommands present in agy 1.5.x.
    "bypass_subcommands": [
        "auth", "doctor", "help", "mcp", "models", "plugin", "remote-control", "update",
        "plugins", "changelog", "conversations", "install", "agent", "agents", "acp",
        "mic-serve",
    ],
}

BYPASS_FLAGS = {"--model", "-m", "--help", "-h", "--version", "-v"}

# agy flags that consume the following token as their value. Used so that a
# flag value is never mistaken for a prompt or a subcommand.
VALUE_FLAGS = {
    "--add-dir", "--agent", "--conversation", "--effort", "--input-format",
    "--json-schema", "--log-file", "--mode", "--model", "-m", "--output-format",
    "--print-timeout", "--project", "--prompt-interactive", "-i", "-r", "--resume",
    "--settings", "--task", "--tier",
}
HEADLESS_FLAGS = {"-p", "--print", "--prompt"}
INTERACTIVE_PROMPT_FLAGS = {"-i", "--prompt-interactive"}
RESUME_BOOL_FLAGS = {"-c", "--continue"}
RESUME_VALUE_FLAGS = {"-r", "--resume", "--conversation"}


def _home(*parts: str) -> str:
    return os.path.join(os.path.expanduser("~"), *parts)


def config_path() -> str:
    if os.environ.get("AGY_ROUTE_CONFIG"):
        return os.path.expanduser(os.environ["AGY_ROUTE_CONFIG"])
    base = os.environ.get("XDG_CONFIG_HOME") or _home(".config")
    return os.path.join(base, "agy-route", "config.json")


def cache_dir() -> str:
    if os.environ.get("AGY_ROUTE_CACHE_DIR"):
        return os.path.expanduser(os.environ["AGY_ROUTE_CACHE_DIR"])
    base = os.environ.get("XDG_CACHE_HOME") or _home(".cache")
    return os.path.join(base, "agy-route")


def quota_path() -> str:
    return os.path.join(cache_dir(), "quota.json")


def history_path() -> str:
    return os.path.join(cache_dir(), "history.jsonl")


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    path = config_path()
    try:
        with open(path, encoding="utf-8") as fh:
            user = json.load(fh)
    except FileNotFoundError:
        user = {}
    except (OSError, ValueError) as exc:
        log(f"warning: ignoring unreadable config {path}: {exc}", force=True)
        user = {}
    if isinstance(user, dict):
        for key, val in user.items():
            if key == "classifier" and isinstance(val, dict):
                cfg["classifier"].update(val)
            elif key == "routing" and isinstance(val, dict):
                for rk, rv in val.items():
                    if rk == "task_preferences" and isinstance(rv, dict):
                        cfg["routing"]["task_preferences"].update(rv)
                    else:
                        cfg["routing"][rk] = rv
            elif key == "tiers" and isinstance(val, dict):
                for tier, cands in val.items():
                    if tier in TIERS and isinstance(cands, list) and cands:
                        cfg["tiers"][tier] = cands
            else:
                cfg[key] = val
    cfg["real_agy_path"] = os.path.expanduser(str(cfg["real_agy_path"]))
    return cfg


# --------------------------------------------------------------------------
# Logging (NFR-3: stderr only)
# --------------------------------------------------------------------------


def log(msg: str, force: bool = False) -> None:
    if force or not os.environ.get("AGY_ROUTE_QUIET"):
        try:
            sys.stderr.write(f"{TAG} {msg}\n")
            sys.stderr.flush()
        except OSError:
            pass


# --------------------------------------------------------------------------
# Quota cache (SRS §4.2, FR-8)
# --------------------------------------------------------------------------


def read_cache() -> dict | None:
    try:
        with open(quota_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("buckets"), dict):
        return None
    return data


def write_cache(state: dict) -> None:
    """Atomic write: PID-suffixed temp file + os.replace (FR-8)."""
    path = quota_path()
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        log(f"warning: could not write {path}: {exc}", force=True)
        try:
            os.unlink(tmp)
        except OSError:
            pass


def active_model_cooldowns(state: dict | None, now: float) -> dict[str, dict]:
    """Return currently active (unexpired) per-model cooldown entries."""
    raw = (state or {}).get("model_cooldowns")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for model, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        until = entry.get("until")
        if isinstance(until, (int, float)) and until > now:
            out[str(model)] = dict(entry)
    return out


def merge_buckets(base: dict | None, updates: dict, source: str, now: float,
                  model_cooldowns: dict[str, dict] | None = None) -> dict:
    state: dict = {"updated_at": int(now), "source": source, "buckets": {}}
    if base and isinstance(base.get("buckets"), dict):
        state["buckets"] = {k: dict(v) for k, v in base["buckets"].items() if isinstance(v, dict)}
    for bucket, fields in updates.items():
        state["buckets"].setdefault(bucket, {}).update(fields)
    cooldowns = active_model_cooldowns(base, now)
    if isinstance(model_cooldowns, dict):
        for model, entry in model_cooldowns.items():
            if isinstance(entry, dict) and isinstance(entry.get("until"), (int, float)) and entry["until"] > now:
                cooldowns[str(model)] = dict(entry)
    if cooldowns:
        state["model_cooldowns"] = cooldowns
    return state


# --------------------------------------------------------------------------
# Routing history / distribution telemetry
# --------------------------------------------------------------------------

_HISTORY_MAX_BYTES = 262_144
_HISTORY_KEEP_LINES = 1000


def append_history(entry: dict) -> None:
    """Append one routing event to history.jsonl with bounded size."""
    path = history_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
        if os.path.getsize(path) > _HISTORY_MAX_BYTES:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
            tail = lines[-_HISTORY_KEEP_LINES:]
            tmp = f"{path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(tail)
            os.replace(tmp, path)
    except OSError as exc:
        log(f"warning: could not update {path}: {exc}")


def read_history(window_hours: float | None = None, now: float | None = None) -> list[dict]:
    """Read recent routing events from history.jsonl."""
    path = history_path()
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw_lines = fh.readlines()
    except OSError:
        return []
    cutoff = None
    if window_hours is not None and window_hours > 0:
        ref = time.time() if now is None else now
        cutoff = ref - float(window_hours) * 3600.0
    out: list[dict] = []
    for ln in raw_lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if cutoff is not None:
            ts = obj.get("ts")
            if not isinstance(ts, (int, float)) or ts < cutoff:
                continue
        out.append(obj)
    return out


def summarize_history(entries: list[dict]) -> dict:
    """Aggregate routing events by model, bucket, tier, and task category."""
    by_model: dict[str, int] = {}
    by_bucket: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    by_task: dict[str, int] = {}
    retries = 0
    for e in entries:
        m = str(e.get("model") or "unknown")
        b = str(e.get("bucket") or "unknown")
        t = str(e.get("tier") or "unknown")
        k = str(e.get("task") or "general")
        by_model[m] = by_model.get(m, 0) + 1
        by_bucket[b] = by_bucket.get(b, 0) + 1
        by_tier[t] = by_tier.get(t, 0) + 1
        by_task[k] = by_task.get(k, 0) + 1
        if e.get("retry"):
            retries += 1
    return {
        "total": len(entries),
        "retries": retries,
        "by_model": by_model,
        "by_bucket": by_bucket,
        "by_tier": by_tier,
        "by_task": by_task,
    }


def _reset_times(bucket: dict) -> list[float]:
    out = []
    for key in ("weekly_reset_at", "five_hour_reset_at"):
        val = bucket.get(key)
        if isinstance(val, (int, float)) and val > 0:
            out.append(float(val))
    return out


def cache_is_fresh(state: dict | None, ttl: float, now: float) -> bool:
    if not state:
        return False
    updated = state.get("updated_at")
    if not isinstance(updated, (int, float)) or now - updated >= ttl or updated > now + 60:
        return False
    for bucket in state["buckets"].values():
        if isinstance(bucket, dict) and any(t <= now for t in _reset_times(bucket)):
            return False
    return True


# --------------------------------------------------------------------------
# Duration helpers
# --------------------------------------------------------------------------

_DUR_RE = _LazyRe(
    r"(\d+(?:\.\d+)?)\s*(d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)\b",
    re.I,
)
_DUR_MULT = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text: str) -> int | None:
    total, found = 0.0, False
    for num, unit in _DUR_RE.findall(text or ""):
        unit = unit.lower()
        key = "m" if unit.startswith("mi") or unit == "m" else unit[0]
        total += float(num) * _DUR_MULT[key]
        found = True
    return int(total) if found else None


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d:
        parts.append(f"{d}d")
    if d or h:
        parts.append(f"{h}h")
    parts.append(f"{m}m")
    return " ".join(parts)


def _to_epoch(val) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        if v > 1e12:  # milliseconds
            v /= 1000.0
        return v if v > 1e9 else None
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if re.fullmatch(r"\d+(\.\d+)?", s):
            return _to_epoch(float(s))
        try:
            from datetime import datetime

            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


# --------------------------------------------------------------------------
# Statusline telemetry ingestion (FR-5, FR-6)
# --------------------------------------------------------------------------

_BUCKET_RES = (
    ("gemini", _LazyRe(r"gemini|orchestrator|hydrogen|carbon|neon|argon|google")),
    ("3p", _LazyRe(r"(?<![a-z0-9])3p(?![a-z0-9])|third|claude|sonnet|opus|haiku|gpt|anthropic|openai|non.?gemini")),
)
_WINDOW_RES = (
    ("five_hour", _LazyRe(r"5\s*[-_ ]?h|five|hour")),
    ("weekly", _LazyRe(r"week|seven|7\s*[-_ ]?d")),
)
_ID_FIELDS = (
    "id", "name", "bucket", "bucketid", "pool", "window", "period", "label", "type",
    "displayname", "modelgroup", "group", "key", "title",
)


def _norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _classify_bucket(text: str) -> str | None:
    text = text.lower()
    for name, rx in _BUCKET_RES:
        if rx.search(text):
            return name
    return None


def _classify_window(text: str) -> str | None:
    text = text.lower()
    for name, rx in _WINDOW_RES:
        if rx.search(text):
            return name
    return None


def _extract_metrics(d: dict, now: float) -> dict | None:
    """Pull remaining-% / reset / disabled fields out of one JSON object."""
    n = {_norm(k): v for k, v in d.items() if isinstance(k, str)}
    out: dict = {}

    def num(*keys):
        for k in keys:
            v = n.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return float(v)
            if isinstance(v, str):
                m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*%?\s*", v)
                if m:
                    return float(m.group(1))
        return None

    frac = num("remainingfraction", "fractionremaining")
    pct = num("remainingpct", "remainingpercent", "remainingpercentage", "percentremaining",
              "pctremaining", "remaining")
    used = num("usedpercentage", "usedpercent", "usedpct", "usagepercent", "usagepct",
               "percentused", "utilization")
    used_frac = num("usedfraction", "fractionused")
    if frac is not None:
        out["remaining_pct"] = frac * 100.0 if frac <= 1.0 else frac
    elif pct is not None:
        out["remaining_pct"] = pct
    elif used is not None:
        if "utilization" in n and used <= 1.0:
            used *= 100.0
        out["remaining_pct"] = 100.0 - used
    elif used_frac is not None:
        out["remaining_pct"] = 100.0 - used_frac * 100.0

    for k in ("resetsat", "resetat", "resettime", "resetsattime", "resetsatepoch", "resetepoch"):
        if k in n:
            ep = _to_epoch(n[k])
            if ep:
                out["reset_at"] = ep
                break
    if "reset_at" not in out:
        secs = num("resetinseconds", "resetsinseconds", "resetseconds", "secondsuntilreset")
        if secs is not None:
            out["reset_at"] = now + secs
    for k in ("resettext", "resetsin", "reset", "resetin", "resetdescription"):
        v = n.get(k)
        if isinstance(v, str) and v.strip():
            out["reset_text"] = v.strip()
            if "reset_at" not in out:
                secs = parse_duration(v)
                if secs is not None:
                    out["reset_at"] = now + secs
                else:
                    ep = _to_epoch(v)
                    if ep:
                        out["reset_at"] = ep
            break
    for k in ("disabled", "isdisabled"):
        if n.get(k) is True:
            out["disabled"] = True
    if "enabled" in n and n["enabled"] is False:
        out["disabled"] = True

    if "remaining_pct" not in out and not out.get("disabled"):
        return None
    if "remaining_pct" in out:
        out["remaining_pct"] = round(max(0.0, min(100.0, out["remaining_pct"])), 2)
    return out


def _model_bucket(payload: dict) -> str | None:
    model = payload.get("model")
    texts = []
    if isinstance(model, str):
        texts.append(model)
    elif isinstance(model, dict):
        texts += [str(model.get(k, "")) for k in ("display_name", "name", "id", "model")]
    return _classify_bucket(" ".join(texts)) if texts else None


def parse_statusline_payload(payload, now: float) -> dict:
    """Return {bucket: {cache fields}} from an arbitrary agy statusline payload.

    The walker is schema-tolerant: it finds any object carrying a remaining /
    used percentage and attributes it to a bucket (gemini / 3p) and window
    (five_hour / weekly) from the surrounding keys and identifying fields.
    """
    records: list[tuple[str | None, str | None, dict]] = []

    def walk(node, tokens: list[str]):
        if isinstance(node, dict):
            own = [str(v) for k, v in node.items()
                   if isinstance(k, str) and _norm(k) in _ID_FIELDS and isinstance(v, str)]
            ctx = " ".join(tokens + own)
            metrics = _extract_metrics(node, now)
            if metrics:
                records.append((_classify_bucket(ctx), _classify_window(ctx), metrics))
            for k, v in node.items():
                if isinstance(v, (dict, list)) and _norm(str(k)) != "model":
                    walk(v, tokens + own + [str(k)])
        elif isinstance(node, list):
            for item in node:
                walk(item, tokens)

    if not isinstance(payload, (dict, list)):
        return {}
    walk(payload, [])
    fallback_bucket = _model_bucket(payload) if isinstance(payload, dict) else None

    updates: dict[str, dict] = {}
    for bucket, window, m in records:
        bucket = bucket or fallback_bucket
        if bucket not in BUCKETS:
            continue
        window = window or "weekly"
        b = updates.setdefault(bucket, {})
        if window == "weekly":
            if "remaining_pct" in m:
                b["weekly_remaining_pct"] = m["remaining_pct"]
            if "reset_at" in m:
                b["weekly_reset_at"] = int(m["reset_at"])
            text = m.get("reset_text")
            if not text and "reset_at" in m:
                text = fmt_duration(m["reset_at"] - now)
            if m.get("remaining_pct", 0) >= 100.0 and not m.get("reset_text"):
                text = "Quota available"
            if text:
                b["weekly_reset_text"] = text
        else:
            if "remaining_pct" in m:
                b["five_hour_remaining_pct"] = m["remaining_pct"]
            b["five_hour_disabled"] = bool(m.get("disabled", False))
            if "reset_at" in m:
                b["five_hour_reset_at"] = int(m["reset_at"])
            if m.get("reset_text"):
                b["five_hour_reset_text"] = m["reset_text"]
    return updates


def render_statusline(state: dict | None, cfg: dict) -> str:
    if not state:
        return "agy-route: no quota data"
    parts = []
    for name in BUCKETS:
        b = state["buckets"].get(name)
        if not isinstance(b, dict):
            continue
        pct = effective_pct(b, cfg, time.time())
        label = "G" if name == "gemini" else "3P"
        parts.append(f"{label} {pct:.0f}%" if pct is not None else f"{label} ?")
    return "quota " + " | ".join(parts) if parts else "agy-route: no quota data"


def statusline_mode(cfg: dict) -> int:
    """FR-5/FR-6. Must never fail loudly: agy renders whatever we print."""
    raw = b""
    try:
        raw = sys.stdin.buffer.read()
    except (OSError, ValueError):
        pass
    now = time.time()
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else None
        if payload is not None:
            try:
                os.makedirs(cache_dir(), exist_ok=True)
                dbg = os.path.join(cache_dir(), "last_statusline.json")
                tmp = f"{dbg}.tmp.{os.getpid()}"
                with open(tmp, "wb") as fh:
                    fh.write(raw)
                os.replace(tmp, dbg)
            except OSError:
                pass
            updates = parse_statusline_payload(payload, now)
            if updates:
                write_cache(merge_buckets(read_cache(), updates, "statusline", now))
    except Exception as exc:  # noqa: BLE001 - statusline must not crash
        log(f"statusline parse error: {exc}")

    chain = (cfg.get("chain_statusline_cmd") or "").strip()
    if chain:
        import subprocess

        try:
            res = subprocess.run(
                chain, shell=True, input=raw, stdout=subprocess.PIPE,
                timeout=float(cfg.get("chain_statusline_timeout_seconds", 2)),
            )
            sys.stdout.buffer.write(res.stdout)
            sys.stdout.flush()
            return 0
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"chained statusline failed: {exc}")
    sys.stdout.write(render_statusline(read_cache(), cfg) + "\n")
    sys.stdout.flush()
    return 0


# --------------------------------------------------------------------------
# Cold-start /usage probe (FR-7)
# --------------------------------------------------------------------------

_ANSI_RE = _LazyRe(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_SECTION_RES = (
    ("gemini", _LazyRe(r"GEMINI\s+MODELS", re.I)),
    ("3p", _LazyRe(r"CLAUDE\s+(?:AND|&)\s+GPT\s+MODELS", re.I)),
)
_PCT_RE = _LazyRe(r"(\d+(?:\.\d+)?)\s*%")
_ISO_TS_RE = _LazyRe(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
_RESET_RE = _LazyRe(
    r"(?:resets?\s*(?:in|at)?\s*:?\s*)((?:\d+\s*[a-z]+\s*){1,4})|((?:\d+\s*[dhm]\s*){2,4})", re.I
)


def parse_usage_text(text: str, now: float) -> dict:
    """Parse the output of ``agy -p /usage`` into {bucket: cache fields}."""
    text = _ANSI_RE.sub("", text or "")
    marks = []
    for bucket, rx in _SECTION_RES:
        for m in rx.finditer(text):
            marks.append((m.start(), m.end(), bucket))
    marks.sort()
    updates: dict[str, dict] = {}
    for i, (_start, end, bucket) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        section = text[end:stop]
        lines = [ln for ln in section.splitlines() if ln.strip()]
        current_window = None
        found: dict[str, dict] = {}
        pending_unlabeled: list[dict] = []
        for idx, line in enumerate(lines):
            low = line.lower()
            win = _classify_window(low)
            if win:
                current_window = win
            entry_window = win or current_window
            pm = _PCT_RE.search(line)
            disabled = bool(re.search(r"\bdisabled\b|\bn/?a\b|not applicable", low))
            if not pm and not (disabled and entry_window):
                continue
            entry: dict = {}
            if pm:
                val = float(pm.group(1))
                if re.search(r"\bused\b", low) and not re.search(r"remain|left|available", low):
                    val = 100.0 - val
                entry["pct"] = max(0.0, min(100.0, val))
            if disabled:
                entry["disabled"] = True
            ctx = line + " " + (lines[idx + 1] if idx + 1 < len(lines) else "")
            if "quota available" in ctx.lower():
                entry["reset_text"] = "Quota available"
            else:
                im = _ISO_TS_RE.search(line)
                ts = _to_epoch(im.group(0)) if im else None
                rm = None if ts else _RESET_RE.search(ctx)
                if ts:
                    entry["reset_at"] = ts
                    entry["reset_text"] = fmt_duration(ts - now)
                elif rm:
                    rt = (rm.group(1) or rm.group(2) or "").strip()
                    secs = parse_duration(rt)
                    if secs is not None:
                        entry["reset_text"] = rt
                        entry["reset_at"] = now + secs
            if entry_window and entry_window not in found:
                found[entry_window] = entry
            elif not entry_window:
                pending_unlabeled.append(entry)
        # Unlabeled percentages: fill five_hour then weekly; a lone one is weekly.
        if pending_unlabeled:
            order = ["weekly"] if len(pending_unlabeled) == 1 else ["five_hour", "weekly"]
            for win, entry in zip(order, pending_unlabeled):
                found.setdefault(win, entry)
        b: dict = {}
        if "weekly" in found:
            e = found["weekly"]
            if "pct" in e:
                b["weekly_remaining_pct"] = round(e["pct"], 2)
            if "reset_at" in e:
                b["weekly_reset_at"] = int(e["reset_at"])
            if e.get("reset_text"):
                b["weekly_reset_text"] = e["reset_text"]
            elif e.get("pct", 0) >= 100.0:
                b["weekly_reset_text"] = "Quota available"
        if "five_hour" in found:
            e = found["five_hour"]
            if "pct" in e:
                b["five_hour_remaining_pct"] = round(e["pct"], 2)
            b["five_hour_disabled"] = bool(e.get("disabled"))
            if "reset_at" in e:
                b["five_hour_reset_at"] = int(e["reset_at"])
            if e.get("reset_text"):
                b["five_hour_reset_text"] = e["reset_text"]
        if b:
            # Tabular output repeats the header on every row, so merge rows
            # into the bucket instead of keeping only the first section.
            prev = updates.setdefault(bucket, {})
            for k, v in b.items():
                prev.setdefault(k, v)
    return updates


def probe_usage(cfg: dict, real: str, now: float) -> tuple[dict | None, str]:
    """Run ``<real> -p /usage`` with a hard timeout. Returns (updates, raw)."""
    import subprocess

    timeout = float(cfg.get("probe_timeout_seconds", 4))
    env = dict(os.environ, AGY_ROUTE_PROBING="1")
    try:
        res = subprocess.run(
            [real, "-p", "/usage"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        log(f"warning: /usage probe timed out after {timeout:g}s")
        return None, ""
    except OSError as exc:
        log(f"warning: /usage probe failed: {exc}")
        return None, ""
    raw = res.stdout.decode("utf-8", "replace") + "\n" + res.stderr.decode("utf-8", "replace")
    updates = parse_usage_text(raw, now)
    return (updates or None), raw


def get_quota_state(cfg: dict, real: str, force_probe: bool = False) -> tuple[dict | None, str]:
    """Return (state, source). Source is cache | probe | stale-cache | none."""
    now = time.time()
    state = read_cache()
    if not force_probe and cache_is_fresh(state, float(cfg.get("cache_ttl_seconds", 300)), now):
        return state, "cache"
    if os.environ.get("AGY_ROUTE_PROBING"):
        return state, "stale-cache" if state else "none"
    updates, _raw = probe_usage(cfg, real, now)
    if updates:
        merged = merge_buckets(state, updates, "probe", now)
        write_cache(merged)
        return merged, "probe"
    if state:
        log("warning: quota probe failed; using stale quota cache")
        return state, "stale-cache"
    return None, "none"


# --------------------------------------------------------------------------
# Policy engine (FR-14..FR-16 + quota-paced task-affinity distribution)
# --------------------------------------------------------------------------

WEEKLY_SECONDS = 7 * 86400.0
FIVE_HOUR_SECONDS = 5 * 3600.0


def _window_pct(bucket: dict, pct_key: str, reset_key: str, now: float) -> float | None:
    val = bucket.get(pct_key)
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return None
    reset = bucket.get(reset_key)
    if isinstance(reset, (int, float)) and 0 < reset <= now:
        return 100.0  # the window has rolled over since we recorded it
    return float(val)


def bucket_status(bucket: dict | None, cfg: dict, now: float) -> tuple[bool, list[str]]:
    """FR-14 predicate. Returns (available, blocking windows)."""
    if not isinstance(bucket, dict):
        return True, []  # unknown bucket -> optimistic
    blocking = []
    weekly = _window_pct(bucket, "weekly_remaining_pct", "weekly_reset_at", now)
    if weekly is not None and weekly < float(cfg["min_weekly_pct"]):
        blocking.append("weekly")
    if not bucket.get("five_hour_disabled", False):
        five = _window_pct(bucket, "five_hour_remaining_pct", "five_hour_reset_at", now)
        if five is not None and five < float(cfg["min_5h_pct"]):
            blocking.append("five_hour")
    return not blocking, blocking


def effective_pct(bucket: dict | None, cfg: dict, now: float) -> float | None:
    if not isinstance(bucket, dict):
        return None
    vals = []
    w = _window_pct(bucket, "weekly_remaining_pct", "weekly_reset_at", now)
    if w is not None:
        vals.append(w)
    if not bucket.get("five_hour_disabled", False):
        f = _window_pct(bucket, "five_hour_remaining_pct", "five_hour_reset_at", now)
        if f is not None:
            vals.append(f)
    return min(vals) if vals else None


def bucket_pace(bucket: dict | None, cfg: dict, now: float) -> float | None:
    """Return quota-remaining / window-time-remaining ratio (<1 fast burn, >1 surplus)."""
    if not isinstance(bucket, dict):
        return None
    paces = []
    w_pct = _window_pct(bucket, "weekly_remaining_pct", "weekly_reset_at", now)
    w_reset = bucket.get("weekly_reset_at")
    if w_pct is not None and isinstance(w_reset, (int, float)) and w_reset > now:
        time_frac = min(1.0, max(0.02, (w_reset - now) / WEEKLY_SECONDS))
        paces.append((w_pct / 100.0) / time_frac)
    if not bucket.get("five_hour_disabled", False):
        f_pct = _window_pct(bucket, "five_hour_remaining_pct", "five_hour_reset_at", now)
        f_reset = bucket.get("five_hour_reset_at")
        if f_pct is not None and isinstance(f_reset, (int, float)) and f_reset > now:
            time_frac = min(1.0, max(0.05, (f_reset - now) / FIVE_HOUR_SECONDS))
            paces.append((f_pct / 100.0) / time_frac)
    return min(paces) if paces else None


def select_candidate_detailed(
    tier: str,
    cfg: dict,
    state: dict | None,
    task_type: str = "general",
    exclude_buckets: set[str] | None = None,
    exclude_models: set[str] | None = None,
    history: list[dict] | None = None,
    now: float | None = None,
) -> tuple[dict | None, dict]:
    """Select the best candidate using task affinity, quota pacing, reserves, and usage weights."""
    now = time.time() if now is None else now
    exclude_buckets = exclude_buckets or set()
    exclude_models = exclude_models or set()
    buckets = (state or {}).get("buckets", {})
    cooldowns = active_model_cooldowns(state, now)
    rcfg = cfg.get("routing") or {}
    strategy = str(rcfg.get("strategy", "balanced")).lower()

    avail: list[tuple[int, dict]] = []
    for idx, cand in enumerate(cfg["tiers"][tier]):
        model = str(cand.get("model", ""))
        bname = cand.get("bucket")
        if bname in exclude_buckets or model in exclude_models or model in cooldowns:
            continue
        ok, _ = bucket_status(buckets.get(bname), cfg, now)
        if ok:
            avail.append((idx, cand))

    if not avail:
        return None, {"strategy": strategy, "task": task_type, "reason": "exhausted"}

    if strategy == "priority":
        return avail[0][1], {"strategy": "priority", "task": task_type, "reason": "priority"}

    # Soft reserve filtering: preserve low pools for high-tier tasks or per-candidate floors.
    reserve_high = float(rcfg.get("reserve_for_high_pct", 15.0))
    non_reserved: list[tuple[int, dict]] = []
    reserved_models: list[str] = []
    for idx, cand in avail:
        eff = effective_pct(buckets.get(cand.get("bucket")), cfg, now)
        is_res = False
        if eff is not None:
            if tier != "high" and reserve_high > 0 and eff < reserve_high:
                is_res = True
            cand_floor = cand.get("min_bucket_pct")
            if isinstance(cand_floor, (int, float)) and eff < float(cand_floor):
                is_res = True
        if is_res:
            reserved_models.append(str(cand.get("model", "")))
        else:
            non_reserved.append((idx, cand))

    pool = non_reserved if non_reserved else avail
    reserve_applied = bool(non_reserved and reserved_models)

    # Precompute per-bucket effective % and reset-window pace for candidates in pool.
    pool_buckets = {c.get("bucket") for _, c in pool}
    b_eff = {b: effective_pct(buckets.get(b), cfg, now) for b in pool_buckets}
    b_pace = {b: bucket_pace(buckets.get(b), cfg, now) for b in pool_buckets}
    known_paces = {b: p for b, p in b_pace.items() if p is not None}

    pace_w = float(rcfg.get("pace_weight", 1.0))
    aff_w = float(rcfg.get("affinity_weight", 1.0))
    bal_w = float(rcfg.get("usage_balance_weight", 1.0))
    rebalance_below = float(rcfg.get("rebalance_below_pct", 35.0))

    # Determine whether comparative reset-window pacing should actively steer pools.
    use_comparative_pace = False
    if pace_w > 0 and len(known_paces) >= 2:
        min_p = min(known_paces.values())
        max_p = max(known_paces.values())
        if min_p < 0.85 or (max_p / max(min_p, 0.05) >= 1.75 and max_p >= 1.5):
            use_comparative_pace = True

    # Recent usage counts for weighted distribution within pool.
    has_weights = bal_w > 0 and any(isinstance(c.get("weight"), (int, float)) for _, c in pool)
    weights = [max(0.01, float(c.get("weight", 1.0))) for _, c in pool]
    w_sum = sum(weights) if has_weights else 1.0
    recent_counts: dict[str, int] = {str(c.get("model", "")): 0 for _, c in pool}
    total_recent = 0
    if has_weights and history:
        for e in history:
            if e.get("tier") == tier:
                m = str(e.get("model", ""))
                if m in recent_counts:
                    recent_counts[m] += 1
                    total_recent += 1

    task_prefs = rcfg.get("task_preferences") or {}
    pref = task_prefs.get(task_type) if isinstance(task_prefs, dict) else None
    pref_models = pref.get("models") if isinstance(pref, dict) and isinstance(pref.get("models"), list) else []
    pref_buckets = pref.get("buckets") if isinstance(pref, dict) and isinstance(pref.get("buckets"), list) else []

    scored: list[tuple[float, int, dict, dict]] = []
    for pos, (idx, cand) in enumerate(pool):
        bname = cand.get("bucket")
        model = str(cand.get("model", ""))
        eff = b_eff.get(bname)
        pace = b_pace.get(bname)

        # 1. Quota pacing / low-quota rebalance score
        q_score = 0.0
        if pace_w > 0:
            if use_comparative_pace and pace is not None:
                q_score = pace_w * 2.5 * max(-2.0, min(2.0, math.log(max(pace, 0.05))))
            else:
                if eff is not None and eff < rebalance_below:
                    q_score = -pace_w * 3.0 * ((rebalance_below - eff) / max(rebalance_below, 1.0))
                if pace is not None and pace < 0.7:
                    q_score = min(q_score, pace_w * 2.5 * max(-2.0, math.log(max(pace, 0.05))))

        # 2. Task-category affinity score
        a_score = 0.0
        if aff_w > 0:
            cand_tasks = [TASK_ALIASES.get(str(t).lower(), str(t).lower()) for t in (cand.get("tasks") or [])]
            if cand_tasks:
                if task_type in cand_tasks:
                    a_score += 2.5 * aff_w
                elif task_type != "general":
                    a_score -= 0.25 * aff_w
            if model in pref_models:
                rank = pref_models.index(model)
                a_score += max(0.5, 2.5 - 0.3 * rank) * aff_w
            if pref_buckets and bname in pref_buckets:
                rank = pref_buckets.index(bname)
                if rank == 0:
                    a_score += 1.5 * aff_w

        # 3. Weight & recent-usage balancing score
        u_score = 0.0
        if has_weights:
            target = weights[pos] / w_sum
            if total_recent > 0:
                actual = recent_counts[model] / total_recent
                u_score = bal_w * 2.0 * (target - actual)
            else:
                u_score = bal_w * 0.5 * target

        total = q_score + a_score + u_score - 0.001 * idx
        scored.append((total, idx, cand, {
            "model": model, "bucket": bname, "total": round(total, 3),
            "quota": round(q_score, 3), "affinity": round(a_score, 3), "balance": round(u_score, 3),
        }))

    scored.sort(key=lambda item: (-item[0], item[1]))
    winner = scored[0][2]
    win_parts = scored[0][3]
    if reserve_applied and scored[0][1] != avail[0][0]:
        reason = "quota-reserve"
    elif abs(win_parts["quota"]) >= max(abs(win_parts["affinity"]), abs(win_parts["balance"])) and win_parts["quota"] != 0:
        reason = "quota-paced"
    elif win_parts["affinity"] > 0:
        reason = f"task-affinity:{task_type}"
    elif has_weights and win_parts["balance"] != 0:
        reason = "usage-balanced"
    else:
        reason = "primary"

    return winner, {
        "strategy": strategy,
        "task": task_type,
        "reason": reason,
        "reserved_skipped": reserved_models if reserve_applied else [],
        "scores": [s[3] for s in scored],
    }


def select_candidate(
    tier: str,
    cfg: dict,
    state: dict | None,
    exclude_buckets: set[str] | None = None,
    task_type: str = "general",
    exclude_models: set[str] | None = None,
    history: list[dict] | None = None,
) -> dict | None:
    cand, _info = select_candidate_detailed(
        tier, cfg, state, task_type=task_type,
        exclude_buckets=exclude_buckets, exclude_models=exclude_models, history=history,
    )
    return cand


def earliest_reset(cfg: dict, state: dict | None) -> str:
    """Human-readable earliest reset across depleted pools and model cooldowns (FR-16)."""
    now = time.time()
    best: tuple[float, str] | None = None
    texts = []
    pools = sorted({c.get("bucket") for t in TIERS for c in cfg["tiers"][t]})
    for name in pools:
        b = (state or {}).get("buckets", {}).get(name)
        if not isinstance(b, dict):
            continue
        _ok, blocking = bucket_status(b, cfg, now)
        times, missing = [], False
        for win in blocking:
            ts = b.get(f"{win}_reset_at")
            if isinstance(ts, (int, float)) and ts > now:
                times.append(float(ts))
            else:
                missing = True
                txt = b.get(f"{win}_reset_text")
                if txt:
                    texts.append(f"{name} {win.replace('_', '-')}: {txt}")
        if times and not missing:
            avail = max(times)
            if best is None or avail < best[0]:
                best = (avail, name)
    for model, entry in active_model_cooldowns(state, now).items():
        until = float(entry["until"])
        if best is None or until < best[0]:
            best = (until, f"{model} cooldown")
    if best:
        return f"{best[1]} in {fmt_duration(best[0] - now)}"
    return "; ".join(texts) if texts else "unknown"


def fmt_pools(state: dict | None, cfg: dict) -> str:
    now = time.time()
    parts = []
    for name in BUCKETS:
        pct = effective_pct((state or {}).get("buckets", {}).get(name), cfg, now)
        parts.append(f"{name}={pct:.1f}%" if pct is not None else f"{name}=?")
    return " ".join(parts)


# --------------------------------------------------------------------------
# Task complexity & category classification (FR-9..FR-13)
# --------------------------------------------------------------------------

HIGH_TERMS = [
    "architect", "design", "refactor", "debug", "root cause", "security", "threat model",
    "audit", "optimize", "migrate", "distributed", "deadlock", "race condition",
    "concurrency", "memory leak", "consensus", "scalability", "zero-downtime",
    "postmortem", "formal verification", "trade-off", "tradeoff", "rfc",
]
MEDIUM_TERMS = [
    "implement", "integrate", "endpoint", "middleware", "database", "schema",
    "pipeline", "deploy", "docker", "kubernetes", "k8s", "terraform", "ci/cd",
    "unit test", "integration test", "test suite", "code review", "pr review", "review",
    "pull request", "edge case",
    "benchmark", "cache", "async", "webhook", "api", "cli", "parser", "compiler",
    "algorithm", "state machine", "retry", "backoff", "pagination", "streaming",
    "websocket", "graphql", "grpc", "sql", "query",
]
LOW_TERMS = [
    "typo", "format", "lint", "rename", "translate", "summarize", "docstring", "comment",
    "commit message", "regex", "one-liner", "explain",
]
# Security-domain vocabulary counts as the "security" signal (one +3 max).
SECURITY_DOMAIN_RE = _LazyRe(
    r"\b(?:jwt|spiffe|spire|oauth|oidc|saml|mtls|tls|x\.?509|cve|vulnerab\w*|exploit\w*|"
    r"crypto\w*|authn|authz|rbac|xss|csrf|ssrf|injection|sandbox\w*|privilege)\b",
    re.I,
)
CODE_BLOCK_RE = _LazyRe(r"```|^(?: {4}|\t)\S", re.M)
STACK_TRACE_RE = _LazyRe(
    r"Traceback \(most recent call last\)|^\s+at [\w$.<>]+\(.*\)$|panic: |goroutine \d+ \[|"
    r"Exception in thread|^\s*File \".+\", line \d+|\bSegmentation fault\b|^\w+(?:\.\w+)*(?:Error|Exception):",
    re.M,
)
FILE_REF_RE = _LazyRe(
    r"(?<![a-z0-9_])[\w./-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|kt|cpp|c|h|hpp|rb|php|sh|sql|yaml|yml|toml|json|tf|proto)\b",
    re.I,
)
MULTI_STEP_RE = _LazyRe(r"^\s*(?:\d+[.)]|[-*])\s+\S", re.M)

# Task category detectors (evaluated with lazy-compiled regexes for <1ms speed).
_TASK_RULES: tuple[tuple[str, tuple[tuple[_LazyRe, float, str], ...]], ...] = (
    ("security", (
        (SECURITY_DOMAIN_RE, 3.0, "security-domain"),
        (_LazyRe(r"\b(?:security|threat\s+model|audit|pentest|hardening|compliance|secret\s+leak)\b", re.I),
         3.0, "security-kw"),
    )),
    ("debug", (
        (STACK_TRACE_RE, 4.0, "stack-trace"),
        (_LazyRe(r"\b(?:debug\w*|root\s+cause|deadlock|race\s+condition|memory\s+leak|crash\w*|panic|"
                 r"segfault|hang(?:s|ing)?|flaky|postmortem|stack\s*trace|traceback|exception|"
                 r"failing|fails|broken|investigate\s+(?:why|the\s+bug|error))\b", re.I),
         3.0, "debug-kw"),
    )),
    ("architecture", (
        (_LazyRe(r"\b(?:architect\w*|system\s+design|design\s+(?:a|an|the|for)|rfc|trade-?offs?|"
                 r"migrat\w*|distributed|scalab\w*|schema\s+design|api\s+design|consensus|"
                 r"zero-downtime|topology|microservice\w*|monolith)\b", re.I),
         3.0, "arch-kw"),
        (_LazyRe(r"\b(?:design|plan(?:ning)?\s+(?:the|a|an)|roadmap)\b", re.I), 2.0, "design-kw"),
    )),
    ("review", (
        (_LazyRe(r"\b(?:code\s+review|pr\s+review|review\s+(?:this|the|my|our)|pull\s+request|"
                 r"diff|critique|edge\s+cases?|spot\s+bugs?)\b", re.I),
         3.0, "review-kw"),
    )),
    ("coding", (
        (_LazyRe(r"\b(?:implement\w*|refactor\w*|write\s+(?:a|an|the)?\s*(?:code|function|class|"
                 r"script|module|unit\s+test\w*|test\w*|endpoint|parser|handler)|"
                 r"build\s+(?:a|an|the)|add\s+(?:support|feature|test\w*|endpoint|retry|caching)|"
                 r"create\s+(?:a|an|the)|fix\s+(?:the|this|a)?\s*(?:bug|issue|test|function)|"
                 r"unit\s+test\w*|integration\s+test\w*|test\s+suite|optimize\w*|algorithm|"
                 r"endpoint|middleware|pipeline|component|parser|compiler|sql|query|webhook|api)\b", re.I),
         2.5, "coding-kw"),
        (CODE_BLOCK_RE, 1.5, "code-block"),
    )),
    ("quick", (
        (_LazyRe(r"\b(?:typo|format|lint|rename|translate|docstring|comment|commit\s+message|"
                 r"regex|one-?liner|bash\s+one-?liner|shell\s+command|chmod|awk|sed|grep|jq|"
                 r"curl|git\s+command)\b", re.I),
         3.0, "quick-kw"),
    )),
    ("research", (
        (_LazyRe(r"\b(?:explain|compare|comparison|versus|vs\.?|summarize|summary|research|"
                 r"investigate|analyze|analysis|how\s+does|what\s+is|why\s+does|overview|"
                 r"explore|survey|document(?:ation)?|deep[- ]dive)\b", re.I),
         2.5, "research-kw"),
    )),
)


def _term_re(term: str) -> _LazyRe:
    body = r"[\s_-]+".join(re.escape(w) for w in re.split(r"[\s-]+", term))
    return _LazyRe(r"(?<![a-z0-9])" + body, re.I)


HIGH_RES = [(t, _term_re(t)) for t in HIGH_TERMS]
MEDIUM_RES = [(t, _term_re(t)) for t in MEDIUM_TERMS]
LOW_RES = [(t, _term_re(t)) for t in LOW_TERMS]


def score_prompt(text: str) -> tuple[int, list[str]]:
    """FR-12 deterministic scorer. Each distinct term counts once."""
    score, reasons = 0, []
    high_hit = set()
    for term, rx in HIGH_RES:
        if rx.search(text):
            score += 3
            high_hit.add(term)
            reasons.append(f"+3 {term}")
    if "security" not in high_hit:
        m = SECURITY_DOMAIN_RE.search(text)
        if m:
            score += 3
            reasons.append(f"+3 security ({m.group(0)})")
    med_bonus = 0
    for term, rx in MEDIUM_RES:
        if rx.search(text):
            med_bonus += 1
            reasons.append(f"+1 {term}")
            if med_bonus >= 2:
                break
    score += med_bonus
    for term, rx in LOW_RES:
        if rx.search(text):
            score -= 3
            reasons.append(f"-3 {term}")
    stripped = text.strip()
    if len(stripped) > 600 or CODE_BLOCK_RE.search(text) or STACK_TRACE_RE.search(text):
        score += 2
        reasons.append("+2 long/code/trace")
    elif len(stripped) < 120 and "\n" not in stripped and \
            not re.search(r"[.!?]\s+\S", stripped):
        score -= 2
        reasons.append("-2 short single sentence")
    files = set(FILE_REF_RE.findall(text))
    if len(files) >= 2:
        score += 1
        reasons.append(f"+1 multi-file ({len(files)})")
    if len(MULTI_STEP_RE.findall(text)) >= 2:
        score += 1
        reasons.append("+1 multi-step")
    return score, reasons


def classify_task(text: str) -> tuple[str, list[str]]:
    """Classify the task category from prompt text. Returns (task_type, signals)."""
    if not text or not text.strip():
        return "general", []
    best_task = "general"
    best_score = 0.0
    signals: list[str] = []
    for task, rules in _TASK_RULES:
        tscore = 0.0
        matched = []
        for rx, weight, label in rules:
            if rx.search(text):
                tscore += weight
                matched.append(label)
        if tscore > 0:
            signals.append(f"{task}:{tscore:g}({','.join(matched)})")
            if tscore > best_score:
                best_score = tscore
                best_task = task
    return best_task, signals


def score_to_tier(score: int) -> str:
    if score <= -2:
        return "low"
    if score >= 3:
        return "high"
    return "medium"


def ollama_tiebreak(text: str, cfg: dict) -> str:
    """FR-13: local LLM tie-breaker; falls back to medium on any failure."""
    import urllib.request

    c = cfg["classifier"]
    body = json.dumps({
        "model": c.get("ollama_model", "qwen2.5:1.5b"),
        "prompt": ("Classify the complexity of this software-engineering task. "
                   "Answer with exactly one word: low, medium, or high.\n\nTask:\n"
                   f"{text[:2000]}\n\nAnswer:"),
        "stream": False,
        "options": {"temperature": 0, "num_predict": 4},
    }).encode()
    req = urllib.request.Request(c.get("ollama_url"), data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=float(c.get("ollama_timeout_ms", 400)) / 1000) as r:
            reply = json.loads(r.read().decode("utf-8", "replace")).get("response", "")
    except Exception:  # noqa: BLE001
        return "medium"
    m = re.search(r"\b(low|medium|high)\b", str(reply).lower())
    return m.group(1) if m else "medium"


def git_dirty_count(timeout: float = 1.0) -> int | None:
    import subprocess

    try:
        res = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return sum(1 for ln in res.stdout.splitlines() if ln.strip())


INLINE_TAG_RE = _LazyRe(r"^\s*!(low|med|medium|high)\b[ \t]*:?\s*", re.I)
_TAG_TOKEN_RE = _LazyRe(r"^\s*!([a-z]+)(?:[:/]([a-z]+))?\b[ \t]*:?\s*", re.I)


def strip_inline_tag(text: str) -> tuple[str, str | None]:
    m = INLINE_TAG_RE.match(text)
    if not m:
        return text, None
    tag = m.group(1).lower()
    return text[m.end():], ("medium" if tag.startswith("med") else tag)


def strip_inline_tags(text: str) -> tuple[str, str | None, str | None]:
    """Strip leading inline !tier and/or !task tags (e.g. !high, !coding, !high:coding)."""
    tier: str | None = None
    task: str | None = None
    cur = text
    for _ in range(2):
        m = _TAG_TOKEN_RE.match(cur)
        if not m:
            break
        parts = [p.lower() for p in (m.group(1), m.group(2)) if p]
        matched_tier = tier
        matched_task = task
        valid = True
        for p in parts:
            if p in ("low", "med", "medium", "high"):
                matched_tier = "medium" if p.startswith("med") else p
            elif p in TASK_ALIASES:
                matched_task = TASK_ALIASES[p]
            else:
                valid = False
                break
        if not valid:
            break
        tier, task = matched_tier, matched_task
        cur = cur[m.end():]
    return cur, tier, task


# --------------------------------------------------------------------------
# Argument parsing (FR-3, FR-10)
# --------------------------------------------------------------------------


class Invocation:
    def __init__(self) -> None:
        self.args: list[str] = []          # forwarded args (with --tier/--task removed)
        self.bypass_reason: str | None = None
        self.headless = False
        self.prompt_index: int | None = None  # index into self.args
        self.interactive_prompt_index: int | None = None
        self.tier_override: str | None = None
        self.task_override: str | None = None
        self.has_inline_override = False
        self.is_resume = False
        self.resume_id: str | None = None
        self.user_effort = False
        self.stream_json_input = False


def parse_invocation(argv: list[str], cfg: dict) -> Invocation:
    inv = Invocation()
    bypass_subs = set(cfg.get("bypass_subcommands") or [])
    args: list[str] = []
    i, positional_seen, after_dd = 0, False, False
    headless_flag_pos: int | None = None
    first_positional: int | None = None
    while i < len(argv):
        a = argv[i]
        if after_dd:
            args.append(a)
            if first_positional is None:
                first_positional = len(args) - 1
            i += 1
            continue
        if a == "--":
            after_dd = True
            args.append(a)
            i += 1
            continue
        if a == "--tier" or a.startswith("--tier="):
            val = a.split("=", 1)[1] if "=" in a else (argv[i + 1] if i + 1 < len(argv) else "")
            i += 1 if "=" in a else 2
            val = val.strip().lower()
            val = "medium" if val in ("med", "medium") else val
            if val not in TIERS:
                log(f"error: --tier must be low|medium|high (got {val!r})", force=True)
                raise SystemExit(2)
            inv.tier_override = val
            continue
        if a == "--task" or a.startswith("--task="):
            val = a.split("=", 1)[1] if "=" in a else (argv[i + 1] if i + 1 < len(argv) else "")
            i += 1 if "=" in a else 2
            val = TASK_ALIASES.get(val.strip().lower(), "")
            if not val:
                log(f"error: --task must be one of {'|'.join(TASK_TYPES)}", force=True)
                raise SystemExit(2)
            inv.task_override = val
            continue
        if not positional_seen and i == 0 and not a.startswith("-") and a in bypass_subs:
            inv.bypass_reason = f"subcommand {a}"
        if a in BYPASS_FLAGS or a.startswith("--model=") or a.startswith("-m="):
            inv.bypass_reason = inv.bypass_reason or f"flag {a.split('=')[0]}"
        flag = a.split("=", 1)[0]
        if flag in ("--effort",):
            inv.user_effort = True
        if flag in RESUME_BOOL_FLAGS:
            inv.is_resume = True
        if flag in RESUME_VALUE_FLAGS:
            inv.is_resume = True
            if "=" in a:
                inv.resume_id = a.split("=", 1)[1].strip() or None
            elif i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                inv.resume_id = argv[i + 1].strip() or None
        if flag == "--input-format":
            val = a.split("=", 1)[1] if "=" in a else (argv[i + 1] if i + 1 < len(argv) else "")
            inv.stream_json_input = val.strip() == "stream-json"
        if flag in HEADLESS_FLAGS:
            inv.headless = True
            args.append(a)
            if "=" in a:
                inv.prompt_index = len(args) - 1  # value embedded: --print=...
            else:
                headless_flag_pos = len(args) - 1
            i += 1
            continue
        if flag in INTERACTIVE_PROMPT_FLAGS:
            args.append(a)
            if "=" in a:
                inv.interactive_prompt_index = len(args) - 1
                i += 1
            else:
                if i + 1 < len(argv):
                    args.append(argv[i + 1])
                    inv.interactive_prompt_index = len(args) - 1
                i += 2
            continue
        if a.startswith("-") and a != "-":
            args.append(a)
            if flag in VALUE_FLAGS and "=" not in a and i + 1 < len(argv):
                if flag in RESUME_VALUE_FLAGS and argv[i + 1].startswith("-"):
                    i += 1
                else:
                    args.append(argv[i + 1])
                    i += 2
            else:
                i += 1
            continue
        # positional
        args.append(a)
        positional_seen = True
        if first_positional is None:
            first_positional = len(args) - 1
        i += 1

    if inv.headless and inv.prompt_index is None:
        if headless_flag_pos is not None and headless_flag_pos + 1 < len(args) \
                and not args[headless_flag_pos + 1].startswith("-"):
            inv.prompt_index = headless_flag_pos + 1
        elif first_positional is not None and args[first_positional] != "--":
            inv.prompt_index = first_positional
        elif first_positional is not None and first_positional + 1 < len(args):
            inv.prompt_index = first_positional + 1
    elif not inv.headless and inv.interactive_prompt_index is None and first_positional is not None:
        if args[first_positional] != "--":
            inv.interactive_prompt_index = first_positional
        elif first_positional + 1 < len(args):
            inv.interactive_prompt_index = first_positional + 1
    inv.args = args
    return inv


def _get_prompt(inv: Invocation, idx: int | None) -> str:
    if idx is None:
        return ""
    tok = inv.args[idx]
    if tok.startswith("-") and "=" in tok and tok.split("=", 1)[0] in (HEADLESS_FLAGS | INTERACTIVE_PROMPT_FLAGS):
        return tok.split("=", 1)[1]
    return tok


def _set_prompt(inv: Invocation, idx: int, text: str) -> None:
    tok = inv.args[idx]
    if tok.startswith("-") and "=" in tok and tok.split("=", 1)[0] in (HEADLESS_FLAGS | INTERACTIVE_PROMPT_FLAGS):
        inv.args[idx] = tok.split("=", 1)[0] + "=" + text
    else:
        inv.args[idx] = text


def classify(inv: Invocation, cfg: dict, stdin_text: str | None) -> tuple[str, str, str, bytes | None]:
    """Resolve tier and task category. Returns (tier, task_type, reason, rewritten stdin)."""
    c = cfg["classifier"]
    new_stdin = None
    # Inline tags (FR-10) - always stripped, even when --tier/--task also given.
    tag_tier, tag_task = None, None
    idx = inv.prompt_index if inv.headless else inv.interactive_prompt_index
    if idx is not None:
        text, tag_tier, tag_task = strip_inline_tags(_get_prompt(inv, idx))
        if tag_tier or tag_task:
            _set_prompt(inv, idx, text)
    elif inv.headless and stdin_text:
        text, tag_tier, tag_task = strip_inline_tags(stdin_text)
        if tag_tier or tag_task:
            stdin_text = text
            new_stdin = text.encode("utf-8")
    inv.has_inline_override = bool(tag_tier or tag_task)

    prompt = _get_prompt(inv, idx)
    if inv.headless and stdin_text:
        prompt = f"{prompt}\n{stdin_text}" if prompt else stdin_text

    # Resolve task category
    if inv.task_override:
        task_type = inv.task_override
    elif tag_task:
        task_type = tag_task
    elif prompt.strip():
        task_type, _task_signals = classify_task(prompt)
    else:
        task_type = "general"

    if inv.tier_override:
        return inv.tier_override, task_type, "--tier", new_stdin
    if tag_tier:
        return tag_tier, task_type, f"!{tag_tier} tag", new_stdin

    if not inv.headless and not prompt.strip():  # FR-11: bare interactive session
        tier = c.get("interactive_default_tier", "medium")
        tier = tier if tier in TIERS else "medium"
        threshold = c.get("git_dirty_file_threshold")
        if isinstance(threshold, int) and threshold >= 0 and tier != "high":
            dirty = git_dirty_count()
            if dirty is not None and dirty > threshold:
                return "high", task_type, f"interactive, {dirty} dirty files > {threshold}", new_stdin
        return tier, task_type, "interactive default", new_stdin

    if not prompt.strip():
        return "medium", task_type, "empty prompt", new_stdin
    score, reasons = score_prompt(prompt)
    tier = score_to_tier(score)
    reason = f"score={score} ({', '.join(reasons) or 'no signals'})"
    if c.get("ollama_enabled") and -1 <= score <= 1:
        tier = ollama_tiebreak(prompt, cfg)
        reason += f"; ollama -> {tier}"
    return tier, task_type, reason, new_stdin


# --------------------------------------------------------------------------
# Execution (FR-4, FR-17)
# --------------------------------------------------------------------------

QUOTA_ERR_RE = _LazyRe(
    r"\b429\b|RESOURCE_EXHAUSTED|rate[ _-]?limit|quota|too many requests|exhausted|capacity",
    re.I,
)


def exec_real(real: str, args: list[str]) -> None:
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except OSError:
        pass
    os.execv(real, [real] + args)


def run_supervised(cmd: list[str], stdin_data: bytes | None) -> tuple[int, bytes]:
    """Run headless agy: stdout inherited, stderr tee'd so we can inspect it."""
    import signal
    import subprocess
    import threading

    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE if stdin_data is not None else None, stderr=subprocess.PIPE,
    )
    old_int = signal.signal(signal.SIGINT, signal.SIG_IGN)  # child gets the tty SIGINT

    def fwd(signum, _frame):
        try:
            proc.send_signal(signum)
        except OSError:
            pass

    old_term = signal.signal(signal.SIGTERM, fwd)
    old_hup = signal.signal(signal.SIGHUP, fwd)
    tail = bytearray()

    def pump():
        out = sys.stderr.buffer
        while True:
            chunk = proc.stderr.read1(65536)  # type: ignore[union-attr]
            if not chunk:
                break
            try:
                out.write(chunk)
                out.flush()
            except OSError:
                pass
            tail.extend(chunk)
            if len(tail) > 65536:
                del tail[: len(tail) - 65536]

    def feed():
        try:
            proc.stdin.write(stdin_data)  # type: ignore[union-attr]
            proc.stdin.close()  # type: ignore[union-attr]
        except OSError:
            pass

    t = threading.Thread(target=pump, daemon=True)
    t.start()
    if stdin_data is not None:
        threading.Thread(target=feed, daemon=True).start()
    rc = proc.wait()
    t.join(timeout=5)
    signal.signal(signal.SIGINT, old_int)
    signal.signal(signal.SIGTERM, old_term)
    signal.signal(signal.SIGHUP, old_hup)
    if rc < 0:
        rc = 128 + (-rc)
    return rc, bytes(tail)


def build_cmd(real: str, cand: dict, inv: Invocation) -> list[str]:
    cmd = [real, "--model", str(cand["model"])]
    if not inv.user_effort and cand.get("effort"):
        cmd += ["--effort", str(cand["effort"])]
    return cmd + inv.args


def _read_piped_stdin() -> bytes | None:
    import stat

    try:
        if sys.stdin is None or sys.stdin.isatty():
            return None
        mode = os.fstat(sys.stdin.fileno()).st_mode
    except (OSError, ValueError):
        return None
    if not (stat.S_ISFIFO(mode) or stat.S_ISREG(mode)):
        return None
    try:
        return sys.stdin.buffer.read()
    except OSError:
        return None


def _fmt_model_effort(cand: dict) -> str:
    return f"{cand['model']} ({cand['effort']})" if cand.get("effort") else str(cand["model"])


def _find_resumed_session(inv: Invocation, state: dict | None, history: list[dict]) -> dict | None:
    """Find the last routed (model, bucket, tier, ts) for a resumed conversation ID or workspace."""
    if inv.resume_id:
        for e in reversed(history):
            if e.get("conv_id") == inv.resume_id and e.get("model"):
                return {
                    "model": str(e["model"]), "bucket": e.get("bucket"),
                    "tier": e.get("tier"), "ts": e.get("ts"),
                }
        return None
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = None
    if cwd:
        for e in reversed(history):
            if e.get("cwd") == cwd and e.get("model"):
                return {
                    "model": str(e["model"]), "bucket": e.get("bucket"),
                    "tier": e.get("tier"), "ts": e.get("ts"),
                }
    return None


def _prev_session_available(prev: dict, cfg: dict, state: dict | None, source: str, now: float) -> bool:
    """Return True if the resumed session's previous model and bucket still have capacity."""
    if state is None or source not in ("cache", "probe"):
        return True
    if prev["model"] in active_model_cooldowns(state, now):
        return False
    bname = prev.get("bucket")
    if bname:
        ok, _ = bucket_status(state.get("buckets", {}).get(bname), cfg, now)
        return ok
    return True


def _run_pre_switch_compact(real: str, inv: Invocation, compact_model: str, cfg: dict) -> bool:
    """Run headless `/compact` on the resumed conversation before switching models. Fail-open."""
    import subprocess

    rcfg = cfg.get("routing") or {}
    timeout = float(rcfg.get("compact_timeout_seconds", 30))
    cmd = [real, "--model", compact_model]
    if inv.resume_id:
        cmd += ["--conversation", inv.resume_id]
    else:
        cmd += ["--continue"]
    cmd += ["-p", "/compact"]
    env = dict(os.environ, AGY_ROUTE_PROBING="1")
    try:
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        log(f"warning: pre-switch /compact timed out after {timeout:g}s; continuing")
        return False
    except OSError as exc:
        log(f"warning: pre-switch /compact failed: {exc}; continuing")
        return False
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip().splitlines()
        detail = err[-1] if err else f"exit {res.returncode}"
        log(f"warning: pre-switch /compact failed ({detail}); continuing")
        return False
    return True


def _history_entry(tier: str, task_type: str, cand: dict, inv: Invocation, retry: bool, ts: int) -> dict:
    entry: dict = {
        "ts": ts, "tier": tier, "task": task_type,
        "model": cand["model"], "bucket": cand.get("bucket"),
        "headless": inv.headless, "retry": retry,
    }
    try:
        entry["cwd"] = os.getcwd()
    except OSError:
        pass
    if inv.resume_id:
        entry["conv_id"] = inv.resume_id
    return entry


def route(argv: list[str], cfg: dict, real: str) -> int:
    inv = parse_invocation(argv, cfg)
    if inv.bypass_reason:
        exec_real(real, inv.args)

    stdin_data = None
    if inv.headless and not inv.stream_json_input:
        stdin_data = _read_piped_stdin()
    stdin_text = stdin_data.decode("utf-8", "replace") if stdin_data else None

    tier, task_type, reason, new_stdin = classify(inv, cfg, stdin_text)
    if new_stdin is not None:
        stdin_data = new_stdin

    rcfg = cfg.get("routing") or {}
    window_h = float(rcfg.get("balance_window_hours", 24))
    history = read_history(window_hours=window_h)
    state, source = get_quota_state(cfg, real)
    now = time.time()

    # Sticky resume: preserve the conversation's existing model (and warm KV/prompt cache)
    # on -c/--continue/-r/--resume/--conversation unless overridden or unavailable.
    sticky_resume = bool(rcfg.get("sticky_resume", True))
    explicit_override = bool(inv.tier_override or inv.task_override or inv.has_inline_override)
    auto_compact = bool(rcfg.get("auto_compact_on_switch", False))
    idle_warn_min = float(rcfg.get("idle_resume_warn_minutes", 60))

    sticky_mode = False
    sticky_prev: dict | None = None
    prev_available = True
    pre_excluded_models: set[str] = set()
    idle_seconds: float | None = None

    if inv.is_resume:
        sticky_prev = _find_resumed_session(inv, state, history)
        if sticky_prev is None:
            sticky_prev = _find_resumed_session(inv, state, read_history(window_hours=None))
        if sticky_prev is not None:
            prev_available = _prev_session_available(sticky_prev, cfg, state, source, now)
            ts_val = sticky_prev.get("ts")
            if isinstance(ts_val, (int, float)) and ts_val > 0 and now > ts_val:
                idle_seconds = now - float(ts_val)

        if sticky_resume and not explicit_override:
            # Fast-fail if fresh telemetry says every pool is exhausted.
            if state is not None and source in ("cache", "probe"):
                any_cand, _ = select_candidate_detailed(tier, cfg, state, task_type=task_type,
                                                        history=history, now=now)
                if any_cand is None:
                    log(f"all quota pools exhausted (tier={tier} | {fmt_pools(state, cfg)}). "
                        f"Earliest reset: {earliest_reset(cfg, state)}", force=True)
                    return 1
            if sticky_prev is None or prev_available:
                sticky_mode = True
            else:
                pre_excluded_models.add(sticky_prev["model"])
                prev_tier = sticky_prev.get("tier")
                if prev_tier in TIERS and TIERS.index(prev_tier) > TIERS.index(tier):
                    tier = prev_tier
                tip = "" if auto_compact else " (tip: /compact to minimize context repush)"
                log(f"resume: previous model {sticky_prev['model']} ({sticky_prev.get('bucket')}) unavailable; "
                    f"re-routing{tip}")

    cand: dict | None = None
    decision: dict = {"reason": "sticky-resume"}
    if sticky_mode:
        cmd = [real] + inv.args
        if sticky_prev:
            log(f"resume: keeping {sticky_prev['model']} ({sticky_prev.get('bucket')}, cache-sticky) | "
                f"{fmt_pools(state, cfg)}")
        else:
            log(f"resume: preserving conversation model (cache-sticky) | {fmt_pools(state, cfg)}")
        if idle_warn_min > 0 and idle_seconds is not None and idle_seconds >= idle_warn_min * 60:
            log(f"resume: session idle {fmt_duration(idle_seconds)} "
                "(prompt cache likely cold; tip: /compact or start a fresh session)")
        if os.environ.get("AGY_ROUTE_DRY_RUN"):
            sys.stderr.write(json.dumps({
                "sticky_resume": True, "tier": tier, "task": task_type, "reason": "sticky-resume",
                "quota_source": source, "idle_seconds": int(idle_seconds) if idle_seconds is not None else None,
                "model": sticky_prev["model"] if sticky_prev else None,
                "bucket": sticky_prev.get("bucket") if sticky_prev else None,
                "cmd": cmd, "headless": inv.headless,
            }) + "\n")
            return 0
        if not inv.headless:
            exec_real(real, inv.args)
    else:
        if state is None:  # NFR-4
            cand, decision = select_candidate_detailed(
                tier, cfg, None, task_type=task_type,
                exclude_models=pre_excluded_models, history=history, now=now,
            )
            cand = cand or cfg["tiers"][tier][0]
            log("warning: no quota telemetry (cache + /usage probe failed); using primary candidate")
        else:
            cand, decision = select_candidate_detailed(
                tier, cfg, state, task_type=task_type,
                exclude_models=pre_excluded_models, history=history, now=now,
            )
            if cand is None and source not in ("cache", "probe"):
                # Stale telemetry must not hard-block: fail open (NFR-4) and let
                # agy itself report a real quota error if there is one.
                cand, decision = select_candidate_detailed(tier, cfg, None, task_type=task_type, history=history)
                cand = cand or cfg["tiers"][tier][0]
                log(f"warning: stale cache says all pools exhausted ({fmt_pools(state, cfg)}); "
                    "ignoring it and using primary candidate")
            if cand is None:  # FR-16
                log(f"all quota pools exhausted (tier={tier} | {fmt_pools(state, cfg)}). "
                    f"Earliest reset: {earliest_reset(cfg, state)}", force=True)
                return 1

        is_model_switch = bool(inv.is_resume and sticky_prev and cand["model"] != sticky_prev["model"])
        will_compact = bool(auto_compact and is_model_switch)
        compact_model = (sticky_prev["model"] if (sticky_prev and prev_available) else cand["model"]) if will_compact else None

        if inv.is_resume and not will_compact and idle_warn_min > 0 and idle_seconds is not None \
                and idle_seconds >= idle_warn_min * 60:
            log(f"resume: session idle {fmt_duration(idle_seconds)} "
                "(prompt cache likely cold; tip: /compact or start a fresh session)")

        cmd = build_cmd(real, cand, inv)
        log(f"tier={tier} | {fmt_pools(state, cfg)} -> {_fmt_model_effort(cand)} "
            f"[task={task_type}, {decision.get('reason', 'primary')}]")

        if os.environ.get("AGY_ROUTE_DRY_RUN"):
            sys.stderr.write(json.dumps({
                "tier": tier, "task": task_type, "reason": reason, "decision": decision,
                "quota_source": source, "model": cand["model"],
                "bucket": cand.get("bucket"), "effort": cand.get("effort"), "cmd": cmd,
                "headless": inv.headless,
                "idle_seconds": int(idle_seconds) if idle_seconds is not None else None,
                "will_pre_compact": will_compact,
                "compact_model": compact_model,
            }) + "\n")
            return 0

        if will_compact and compact_model:
            log(f"resume: running pre-switch /compact on {compact_model} before switching to {cand['model']}")
            _run_pre_switch_compact(real, inv, compact_model, cfg)

        append_history(_history_entry(tier, task_type, cand, inv, retry=False, ts=int(time.time())))

        if not inv.headless:
            exec_real(real, cmd[1:])  # FR-4: process replacement

    # FR-17: headless supervision with per-model/bucket cooldown & failover retry.
    can_replay = stdin_data is not None or sys.stdin is None or _stdin_is_tty()
    max_retries = max(0, int(rcfg.get("max_failover_retries", 1)))
    cooldown_scope = str(rcfg.get("cooldown_scope", "auto")).lower()
    model_cd = float(rcfg.get("model_cooldown_seconds", 600))
    bucket_cd = float(cfg.get("quota_error_cooldown_seconds", 900))
    excluded_models: set[str] = set(pre_excluded_models)
    excluded_buckets: set[str] = set()

    rc, err = run_supervised(cmd, stdin_data)
    retries_done = 0
    while rc != 0 and QUOTA_ERR_RE.search(err.decode("utf-8", "replace")):
        failed_cand = cand or sticky_prev or {}
        failed_model = str(failed_cand.get("model") or "")
        failed_bucket = failed_cand.get("bucket")
        now = time.time()
        if failed_model:
            excluded_models.add(failed_model)

        base_state = read_cache() or state
        cur_cooldowns = active_model_cooldowns(base_state, now)
        has_sibling = bool(failed_bucket) and any(
            c.get("bucket") == failed_bucket
            and str(c.get("model", "")) not in excluded_models
            and str(c.get("model", "")) not in cur_cooldowns
            for c in cfg["tiers"][tier]
        )
        poison_bucket = (
            cooldown_scope == "bucket"
            or (cooldown_scope == "auto" and not has_sibling)
        )
        new_model_cd = (
            {failed_model: {"until": int(now + model_cd), "bucket": failed_bucket, "reason": "429"}}
            if failed_model else None
        )
        bucket_updates: dict = {}
        if poison_bucket and failed_bucket:
            until = int(now + bucket_cd)
            log(f"quota/rate-limit error on {failed_bucket} bucket ({failed_model or 'resumed'}); "
                f"marking it 0.0% for {fmt_duration(bucket_cd)}")
            bucket_updates[failed_bucket] = {
                "weekly_remaining_pct": 0.0, "five_hour_remaining_pct": 0.0,
                "weekly_reset_at": until, "five_hour_reset_at": until,
                "five_hour_disabled": False,
            }
            excluded_buckets.add(failed_bucket)
        elif failed_model:
            log(f"quota/rate-limit error on model {failed_model} ({failed_bucket}); "
                f"cooling down model for {fmt_duration(model_cd)}")
        if bucket_updates or new_model_cd:
            state = merge_buckets(base_state, bucket_updates, "429", now, model_cooldowns=new_model_cd)
            write_cache(state)

        if retries_done >= max_retries:
            break
        if not can_replay:
            log("cannot replay consumed stdin; not retrying")
            return rc
        alt, alt_decision = select_candidate_detailed(
            tier, cfg, state, task_type=task_type,
            exclude_buckets=excluded_buckets, exclude_models=excluded_models,
            history=history, now=now,
        )
        if alt is None:
            log(f"no alternate pool available. Earliest reset: {earliest_reset(cfg, state)}", force=True)
            return rc
        cand = alt
        sticky_mode = False
        retries_done += 1
        cmd = build_cmd(real, cand, inv)
        log(f"retry: tier={tier} | {fmt_pools(state, cfg)} -> {_fmt_model_effort(cand)} "
            f"[task={task_type}, {alt_decision.get('reason', 'failover')}]")
        append_history(_history_entry(tier, task_type, cand, inv, retry=True, ts=int(now)))
        rc, err = run_supervised(cmd, stdin_data)
    return rc


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (OSError, ValueError):
        return False


# --------------------------------------------------------------------------
# Wrapper-only commands
# --------------------------------------------------------------------------


def self_path() -> str:
    return os.path.realpath(os.path.abspath(__file__))


def launcher_path() -> str:
    """The fast launcher (`agy-route`) next to this module, else this module."""
    cand = os.path.join(os.path.dirname(self_path()), "agy-route")
    return cand if os.path.isfile(cand) else self_path()


def _is_self(path: str) -> bool:
    for me in {self_path(), launcher_path(), os.path.abspath(sys.argv[0] or self_path())}:
        try:
            if os.path.samefile(path, me):
                return True
        except OSError:
            pass
    return False


def recursion_guard(real: str) -> None:
    """FR-2: real_agy_path must exist and must not be this wrapper (inode check)."""
    if not os.path.isfile(real) or not os.access(real, os.X_OK):
        log(f"error: real_agy_path {real!r} is not an executable file "
            f"(edit {config_path()})", force=True)
        raise SystemExit(2)
    if _is_self(real):
        log(f"error: real_agy_path {real!r} resolves to agy-route itself; "
            f"point it at the real agy binary in {config_path()}", force=True)
        raise SystemExit(2)


def _has_task_affinity(cfg: dict) -> bool:
    rcfg = cfg.get("routing") or {}
    if rcfg.get("task_preferences"):
        return True
    return any(c.get("tasks") for t in TIERS for c in cfg["tiers"][t])


def cmd_status(cfg: dict, real: str, force_probe: bool) -> int:
    state, source = get_quota_state(cfg, real, force_probe=force_probe)
    now = time.time()
    rcfg = cfg.get("routing") or {}
    strategy = rcfg.get("strategy", "balanced")
    window_h = float(rcfg.get("balance_window_hours", 24))
    history = read_history(window_hours=window_h, now=now)

    out = sys.stdout
    out.write(f"agy-route {VERSION}\nconfig: {config_path()}\ncache:  {quota_path()} "
              f"(source={source}")
    if state:
        out.write(f", age={int(now - state.get('updated_at', now))}s")
    out.write(f")\nreal agy: {real}\nstrategy: {strategy}\n\n")
    for name in BUCKETS:
        b = (state or {}).get("buckets", {}).get(name)
        if not isinstance(b, dict):
            out.write(f"  {name:7s} no data\n")
            continue
        ok, blocking = bucket_status(b, cfg, now)
        five = "disabled" if b.get("five_hour_disabled") else f"{b.get('five_hour_remaining_pct', '?')}%"
        pace = bucket_pace(b, cfg, now)
        pace_str = f"  pace={pace:.2f}x" if pace is not None else ""
        out.write(f"  {name:7s} weekly={b.get('weekly_remaining_pct', '?')}% "
                  f"({b.get('weekly_reset_text', '-')})  5h={five}{pace_str}  "
                  f"{'OK' if ok else 'DEPLETED: ' + ','.join(blocking)}\n")

    cooldowns = active_model_cooldowns(state, now)
    if cooldowns:
        out.write("\nModel cooldowns:\n")
        for model, entry in sorted(cooldowns.items()):
            rem = fmt_duration(float(entry["until"]) - now)
            out.write(f"  {model} ({entry.get('bucket', '?')})  {rem} remaining\n")

    out.write("\n")
    for tier in TIERS:
        cand, info = select_candidate_detailed(tier, cfg, state, task_type="general",
                                               history=history, now=now)
        dest = _fmt_model_effort(cand) if cand else \
            f"BLOCKED (earliest reset: {earliest_reset(cfg, state)})"
        suffix = f"  [{info['reason']}]" if cand and info.get("reason") not in ("primary", "priority") else ""
        out.write(f"  {tier:6s} -> {dest}{suffix}\n")

    if _has_task_affinity(cfg):
        out.write("\nTask routing preview (medium / high):\n")
        for task in TASK_TYPES:
            if task == "general":
                continue
            m_cand, _ = select_candidate_detailed("medium", cfg, state, task_type=task,
                                                  history=history, now=now)
            h_cand, _ = select_candidate_detailed("high", cfg, state, task_type=task,
                                                  history=history, now=now)
            m_str = m_cand["model"] if m_cand else "BLOCKED"
            h_str = h_cand["model"] if h_cand else "BLOCKED"
            out.write(f"  {task:12s} med={m_str:28s} high={h_str}\n")

    if history:
        s = summarize_history(history)
        total = s["total"]
        b_parts = [f"{k}={v} ({100.0 * v / total:.0f}%)"
                   for k, v in sorted(s["by_bucket"].items(), key=lambda kv: -kv[1])]
        m_parts = [f"{k}={v} ({100.0 * v / total:.0f}%)"
                   for k, v in sorted(s["by_model"].items(), key=lambda kv: -kv[1])[:4]]
        out.write(f"\nRecent usage ({window_h:g}h, {total} runs, {s['retries']} retries):\n")
        out.write(f"  pools:  {', '.join(b_parts)}\n")
        out.write(f"  models: {', '.join(m_parts)}\n")
    return 0


def _fmt_dist_section(title: str, counts: dict[str, int], total: int) -> str:
    if not counts or total <= 0:
        return ""
    lines = [f"{title}:"]
    width = max(len(k) for k in counts)
    for key, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        pct = 100.0 * cnt / total
        bar = "#" * int(round(pct / 5.0))
        lines.append(f"  {key:<{width}}  {cnt:4d}  {pct:5.1f}%  {bar}")
    return "\n".join(lines) + "\n"


def cmd_stats(cfg: dict, argv: list[str]) -> int:
    as_json = "--json" in argv
    show_all = "--all" in argv
    rcfg = cfg.get("routing") or {}
    hours: float | None = None if show_all else float(rcfg.get("balance_window_hours", 24))
    if "--hours" in argv:
        idx = argv.index("--hours")
        if idx + 1 < len(argv):
            try:
                hours = float(argv[idx + 1])
            except ValueError:
                log(f"error: --hours expects a number (got {argv[idx + 1]!r})", force=True)
                return 2
    entries = read_history(window_hours=hours)
    summary = summarize_history(entries)
    summary["window_hours"] = hours
    summary["history_path"] = history_path()
    if as_json:
        print(json.dumps(summary, indent=2))
        return 0
    window_label = "all time" if hours is None else f"last {hours:g}h"
    out = sys.stdout
    out.write(f"agy-route usage distribution ({window_label})\n")
    out.write(f"history: {history_path()}\n")
    out.write(f"total:   {summary['total']} routed runs ({summary['retries']} failover retries)\n\n")
    if summary["total"] == 0:
        out.write("No routing history recorded in this window.\n")
        return 0
    for title, key in (("By pool", "by_bucket"), ("By model", "by_model"),
                       ("By tier", "by_tier"), ("By task", "by_task")):
        out.write(_fmt_dist_section(title, summary[key], summary["total"]) + "\n")
    return 0


def cmd_classify(cfg: dict, text: str) -> int:
    cleaned, tag, task_tag = strip_inline_tags(text)
    score, reasons = score_prompt(cleaned)
    tier = tag or score_to_tier(score)
    if not tag and cfg["classifier"].get("ollama_enabled") and -1 <= score <= 1:
        tier = ollama_tiebreak(cleaned, cfg)
        reasons.append(f"ollama -> {tier}")
    detected_task, task_signals = classify_task(cleaned)
    task = task_tag or detected_task
    state = read_cache()
    window_h = float((cfg.get("routing") or {}).get("balance_window_hours", 24))
    history = read_history(window_hours=window_h)
    cand, decision = select_candidate_detailed(tier, cfg, state, task_type=task, history=history)
    print(json.dumps({
        "tier": tier,
        "task": task,
        "score": score,
        "tag": tag,
        "task_tag": task_tag,
        "reasons": reasons,
        "task_signals": task_signals,
        "selected": cand["model"] if cand else None,
        "decision": decision,
    }, indent=2))
    return 0


def cmd_probe(cfg: dict, real: str) -> int:
    now = time.time()
    updates, raw = probe_usage(cfg, real, now)
    print("---- raw /usage output ----")
    print(raw.strip())
    print("---- parsed ----")
    print(json.dumps(updates, indent=2))
    if updates:
        write_cache(merge_buckets(read_cache(), updates, "probe", now))
        return 0
    return 1


# --------------------------------------------------------------------------
# Model discovery & quota-aware config rebalancer (--route-rebalance)
# --------------------------------------------------------------------------

_MODEL_LINE_RE = _LazyRe(r"^([a-z0-9][a-z0-9._-]{2,})(?:(?:\s{2,}|\t+)(.*))?$", re.I)
_MODEL_SKIP_PREFIXES = (
    "fetching", "loading", "available", "model", "models", "id", "name",
    "error", "warning", "usage", "note", "total", "---", "===",
)


def _model_profile(slug: str, display: str = "") -> dict:
    """Infer bucket, family, and effort level from a model slug / display name."""
    low = f"{slug} {display}".lower()
    bucket = _classify_bucket(low) or "3p"
    if "orchestrator" in low:
        if "neon" in low:
            family = "orchestrator-neon"
        elif "argon" in low:
            family = "orchestrator-argon"
        else:
            family = "orchestrator-carbon"
    elif "neon" in low:
        family = "neon"
    elif "carbon" in low:
        family = "carbon"
    elif "hydrogen" in low:
        family = "hydrogen"
    elif "opus" in low:
        family = "opus"
    elif "sonnet" in low:
        family = "sonnet"
    elif "haiku" in low:
        family = "haiku"
    elif "gpt" in low:
        family = "gpt"
    else:
        family = "other"

    effort = None
    if re.search(r"(?:^|[-_\s(])xhigh(?:$|[-_\s)])", low):
        effort = "xhigh"
    elif re.search(r"(?:^|[-_\s(])high(?:$|[-_\s)])", low):
        effort = "high"
    elif re.search(r"(?:^|[-_\s(])med(?:ium)?(?:$|[-_\s)])", low):
        effort = "medium"
    elif re.search(r"(?:^|[-_\s(])low(?:$|[-_\s)])", low):
        effort = "low"
    elif family == "orchestrator-neon":
        effort = "high"
    elif family in ("orchestrator-carbon", "orchestrator-argon"):
        effort = "medium"

    return {
        "model": slug,
        "display": display.strip() or slug,
        "bucket": bucket,
        "family": family,
        "effort": effort,
    }


def parse_models_text(text: str) -> list[dict]:
    """Parse output of ``agy models`` into a list of model profile dicts."""
    clean = _ANSI_RE.sub("", text or "")
    stripped = clean.strip()
    if stripped.startswith("["):
        try:
            arr = json.loads(stripped)
            if isinstance(arr, list):
                out = []
                seen: set[str] = set()
                for item in arr:
                    if isinstance(item, str) and item.strip():
                        slug, disp = item.strip(), ""
                    elif isinstance(item, dict):
                        slug = str(item.get("id") or item.get("model") or item.get("slug") or "").strip()
                        disp = str(item.get("display_name") or item.get("name") or "").strip()
                    else:
                        continue
                    if slug and slug not in seen:
                        seen.add(slug)
                        out.append(_model_profile(slug, disp))
                return out
        except ValueError:
            pass

    models: list[dict] = []
    seen_slugs: set[str] = set()
    for raw_line in clean.splitlines():
        # Strip spinner overwrites before the final carriage return on a line.
        line = raw_line.split("\r")[-1].strip()
        if not line:
            continue
        first_word = line.split()[0].lower().rstrip(":")
        if first_word in _MODEL_SKIP_PREFIXES:
            continue
        m = _MODEL_LINE_RE.match(line)
        if not m:
            continue
        slug = m.group(1).strip()
        display = (m.group(2) or "").strip()
        # Require a hyphen/dot/digit in slug or a non-empty display name to avoid prose lines.
        if not display and not re.search(r"[-.\d]", slug):
            continue
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            models.append(_model_profile(slug, display))
    return models


def probe_models(cfg: dict, real: str) -> tuple[list[dict], str]:
    """Run ``<real> models`` with timeout and parse available models."""
    import subprocess

    timeout = float(cfg.get("models_timeout_seconds", 15))
    env = dict(os.environ, AGY_ROUTE_PROBING="1")
    try:
        res = subprocess.run(
            [real, "models"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        log(f"warning: `agy models` timed out after {timeout:g}s")
        return [], ""
    except OSError as exc:
        log(f"warning: `agy models` failed: {exc}")
        return [], ""
    raw = res.stdout.decode("utf-8", "replace") + "\n" + res.stderr.decode("utf-8", "replace")
    return parse_models_text(raw), raw


# Curated per-(tier, bucket) preference templates for automatic model selection.
# Each entry is (family, effort_or_None, tasks, min_bucket_pct_or_None).
_REBALANCE_TEMPLATES: dict[str, dict[str, list[tuple[str, str | None, list[str], float | None]]]] = {
    "low": {
        "gemini": [
            ("hydrogen", "low", ["quick", "research", "general"], None),
            ("carbon", "low", ["quick", "research", "general"], None),
            ("hydrogen", "medium", ["quick", "research", "general"], None),
            ("orchestrator-argon", None, ["quick", "research", "general"], None),
        ],
        "3p": [
            ("sonnet", "low", ["coding", "review", "debug"], 15.0),
            ("haiku", None, ["quick", "coding", "general"], 15.0),
            ("gpt", "low", ["quick", "general"], None),
            ("opus", "low", ["review", "security"], 20.0),
        ],
    },
    "medium": {
        "gemini": [
            ("orchestrator-carbon", None, ["architecture", "research", "general"], None),
            ("carbon", "medium", ["quick", "research", "general"], None),
            ("orchestrator-argon", None, ["quick", "research", "general"], None),
            ("hydrogen", "medium", ["quick", "general"], None),
        ],
        "3p": [
            ("sonnet", "medium", ["coding", "review", "debug", "security"], 15.0),
            ("gpt", "medium", ["quick", "research", "general"], None),
            ("opus", "medium", ["security", "review"], 25.0),
        ],
    },
    "high": {
        "gemini": [
            ("orchestrator-neon", None, ["architecture", "research", "general"], None),
            ("neon", "high", ["coding", "debug", "architecture"], None),
            ("neon", "xhigh", ["architecture", "debug"], None),
            ("carbon", "high", ["coding", "research"], None),
        ],
        "3p": [
            ("opus", "high", ["security", "review", "architecture", "debug"], 20.0),
            ("sonnet", "high", ["coding", "debug"], None),
        ],
    },
}
_TIER_MAX_PER_BUCKET = {"low": 1, "medium": 2, "high": 2}
_DEFAULT_TASK_PREFS: dict[str, dict[str, list[str]]] = {
    "architecture": {"buckets": ["gemini", "3p"]},
    "research": {"buckets": ["gemini", "3p"]},
    "coding": {"buckets": ["3p", "gemini"]},
    "review": {"buckets": ["3p", "gemini"]},
    "security": {"buckets": ["3p", "gemini"]},
    "debug": {"buckets": ["3p", "gemini"]},
    "quick": {"buckets": ["gemini", "3p"]},
}


def _compute_pool_shares(cfg: dict, state: dict | None, now: float) -> tuple[dict[str, float], dict[str, dict]]:
    """Compute target pool distribution shares from remaining quota and reset pacing."""
    buckets = (state or {}).get("buckets", {})
    caps: dict[str, float] = {}
    metrics: dict[str, dict] = {}
    for name in BUCKETS:
        b = buckets.get(name)
        ok, blocking = bucket_status(b, cfg, now)
        eff = effective_pct(b, cfg, now)
        pace = bucket_pace(b, cfg, now)
        metrics[name] = {"ok": ok, "blocking": blocking, "effective_pct": eff, "pace": pace}
        if not ok:
            caps[name] = 0.0
        else:
            base = max(0.05, (eff if eff is not None else 50.0) / 100.0)
            if pace is not None:
                base *= max(0.35, min(2.5, math.sqrt(max(pace, 0.05))))
            caps[name] = base

    total = sum(caps.values())
    if total <= 0:
        shares = {name: round(1.0 / len(BUCKETS), 2) for name in BUCKETS}
    elif any(v == 0.0 for v in caps.values()):
        healthy = [k for k, v in caps.items() if v > 0.0]
        depleted = [k for k, v in caps.items() if v == 0.0]
        h_share = (1.0 - 0.05 * len(depleted)) / len(healthy)
        shares = {k: (h_share if k in healthy else 0.05) for k in BUCKETS}
    else:
        raw_g = caps["gemini"] / total
        g_clamped = max(0.15, min(0.85, raw_g))
        shares = {"gemini": g_clamped, "3p": 1.0 - g_clamped}

    return {k: round(v, 3) for k, v in shares.items()}, metrics


def _match_template(models: list[dict], bucket: str, family: str, effort: str | None,
                    used: set[str]) -> dict | None:
    for m in models:
        if m["model"] in used or m["bucket"] != bucket or m["family"] != family:
            continue
        if effort is not None and m["effort"] != effort:
            continue
        return m
    return None


def _rebalance_task_prefs(shares: dict[str, float], metrics: dict[str, dict], cfg: dict) -> dict[str, dict]:
    """Adapt task bucket preferences to pool health while keeping natural strengths when balanced."""
    rcfg = cfg.get("routing") or {}
    reserve_floor = float(rcfg.get("reserve_for_high_pct", 15.0))
    g_share, p_share = shares["gemini"], shares["3p"]
    g_eff = metrics["gemini"]["effective_pct"]
    p_eff = metrics["3p"]["effective_pct"]
    g_low = not metrics["gemini"]["ok"] or (g_eff is not None and g_eff < reserve_floor)
    p_low = not metrics["3p"]["ok"] or (p_eff is not None and p_eff < reserve_floor)

    prefs = {k: {"buckets": list(v["buckets"])} for k, v in _DEFAULT_TASK_PREFS.items()}
    if g_low and not p_low:
        return {k: {"buckets": ["3p", "gemini"]} for k in prefs}
    if p_low and not g_low:
        return {k: {"buckets": ["gemini", "3p"]} for k in prefs}

    if g_share >= 0.70:
        for task in ("quick", "research", "coding", "debug"):
            prefs[task] = {"buckets": ["gemini", "3p"]}
    elif p_share >= 0.70:
        for task in ("quick", "research", "coding", "debug"):
            prefs[task] = {"buckets": ["3p", "gemini"]}
    return prefs


def rebalance_config(
    cfg: dict,
    discovered_models: list[dict] | None,
    state: dict | None,
    prune: bool = True,
    now: float | None = None,
) -> tuple[dict, dict]:
    """Compute a rebalanced config dict and summary report from live models + quota."""
    now = time.time() if now is None else now
    shares, pool_metrics = _compute_pool_shares(cfg, state, now)
    models = discovered_models or []
    by_slug = {m["model"]: m for m in models}
    by_display = {m["display"].lower(): m for m in models}

    new_tiers: dict[str, list[dict]] = {}
    pruned: list[dict] = []
    added: list[dict] = []

    for tier in TIERS:
        existing = cfg["tiers"].get(tier) or []
        kept: list[dict] = []
        used_slugs: set[str] = set()

        for cand in existing:
            raw_name = str(cand.get("model", ""))
            matched = by_slug.get(raw_name) or by_display.get(raw_name.lower())
            if models and matched is None and prune:
                pruned.append({"tier": tier, "model": raw_name, "bucket": cand.get("bucket")})
                continue
            item = dict(cand)
            if matched is not None:
                item["model"] = matched["model"]
                item["bucket"] = matched["bucket"]
                # Drop explicit --effort if upgraded to a slug that encodes effort.
                if raw_name != matched["model"]:
                    item.pop("effort", None)
            if item["model"] in used_slugs:
                continue
            used_slugs.add(item["model"])
            kept.append(item)

        # Fill missing slots per bucket from discovered live models.
        if models:
            max_per = _TIER_MAX_PER_BUCKET[tier]
            for bname in BUCKETS:
                cur_in_bucket = [c for c in kept if c.get("bucket") == bname]
                slots_left = max_per - len(cur_in_bucket)
                if slots_left <= 0:
                    continue
                for family, effort, tasks, min_pct in _REBALANCE_TEMPLATES[tier][bname]:
                    if slots_left <= 0:
                        break
                    m = _match_template(models, bname, family, effort, used_slugs)
                    if m is None:
                        continue
                    entry: dict = {
                        "model": m["model"],
                        "bucket": bname,
                        "tasks": list(tasks),
                    }
                    if min_pct is not None:
                        entry["min_bucket_pct"] = min_pct
                    kept.append(entry)
                    used_slugs.add(m["model"])
                    added.append({"tier": tier, "model": m["model"], "bucket": bname})
                    slots_left -= 1

            # Fallback if a tier somehow ended up empty.
            if not kept and models:
                m = models[0]
                kept.append({"model": m["model"], "bucket": m["bucket"], "tasks": ["general"]})
                added.append({"tier": tier, "model": m["model"], "bucket": m["bucket"]})

        # Assign quota-driven weights across buckets and siblings within each bucket.
        by_b: dict[str, list[dict]] = {}
        for c in kept:
            by_b.setdefault(str(c.get("bucket", "3p")), []).append(c)

        present_buckets = list(by_b.keys())
        b_share_sum = sum(shares.get(b, 0.5) for b in present_buckets) or 1.0
        for bname, cands in by_b.items():
            b_share = shares.get(bname, 0.5) / b_share_sum
            if len(cands) == 1:
                splits = [1.0]
            elif len(cands) == 2:
                splits = [0.65, 0.35]
            else:
                raw_s = [0.6 ** i for i in range(len(cands))]
                s_sum = sum(raw_s)
                splits = [x / s_sum for x in raw_s]
            for cand, frac in zip(cands, splits):
                cand["weight"] = max(0.05, round(b_share * frac, 2))

        # Normalize weights cleanly to sum to 1.0 and order highest weight first.
        kept.sort(key=lambda c: (-float(c.get("weight", 0.0)), str(c.get("model", ""))))
        w_total = sum(float(c["weight"]) for c in kept)
        if kept and w_total > 0:
            norm = [round(float(c["weight"]) / w_total, 2) for c in kept]
            diff = round(1.0 - sum(norm), 2)
            norm[0] = max(0.05, round(norm[0] + diff, 2))
            for c, w in zip(kept, norm):
                c["weight"] = w

        new_tiers[tier] = kept

    new_routing = dict(cfg.get("routing") or DEFAULT_CONFIG["routing"])
    new_routing["strategy"] = "balanced"
    new_routing["task_preferences"] = _rebalance_task_prefs(shares, pool_metrics, cfg)

    report = {
        "discovered_count": len(models),
        "pool_shares": shares,
        "pool_metrics": pool_metrics,
        "pruned": pruned,
        "added": added,
        "tiers": new_tiers,
        "task_preferences": new_routing["task_preferences"],
    }
    return {"routing": new_routing, "tiers": new_tiers}, report


def write_config_atomic(updates: dict, real: str) -> str:
    """Merge updates into config.json and write atomically."""
    cpath = config_path()
    try:
        with open(cpath, encoding="utf-8") as fh:
            raw_cfg = json.load(fh)
        if not isinstance(raw_cfg, dict):
            raw_cfg = {}
    except (OSError, ValueError):
        raw_cfg = {k: v for k, v in DEFAULT_CONFIG.items()
                   if k not in ("bypass_subcommands", "chain_statusline_timeout_seconds")}
        raw_cfg["real_agy_path"] = real

    for k, v in updates.items():
        raw_cfg[k] = v

    os.makedirs(os.path.dirname(cpath), exist_ok=True)
    tmp = f"{cpath}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(raw_cfg, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, cpath)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return cpath


def cmd_rebalance(cfg: dict, real: str, argv: list[str]) -> int:
    dry_run = "--dry-run" in argv
    prune = "--no-prune" not in argv
    no_probe = "--no-probe" in argv
    as_json = "--json" in argv
    now = time.time()

    models, _raw_models = probe_models(cfg, real)
    if not models:
        log("warning: could not discover models via `agy models`; rebalancing existing config models only")

    if no_probe:
        state = read_cache()
        source = "cache" if state else "none"
    else:
        state, source = get_quota_state(cfg, real, force_probe=True)

    updates, report = rebalance_config(cfg, models, state, prune=prune, now=now)
    report["quota_source"] = source
    report["config_path"] = config_path()
    report["dry_run"] = dry_run

    if not dry_run:
        write_config_atomic(updates, real)

    if as_json:
        print(json.dumps(report, indent=2))
        return 0

    out = sys.stdout
    mode = "DRY RUN (no changes written)" if dry_run else f"updated {config_path()}"
    out.write(f"agy-route rebalance ({mode})\n")
    out.write(f"models discovered: {report['discovered_count']}  |  quota source: {source}\n")
    for bname in BUCKETS:
        m = report["pool_metrics"][bname]
        pct = f"{m['effective_pct']:.1f}%" if m["effective_pct"] is not None else "?"
        pace = f" pace={m['pace']:.2f}x" if m["pace"] is not None else ""
        share = report["pool_shares"][bname] * 100.0
        out.write(f"  {bname:7s} remaining={pct:6s}{pace}  -> target share {share:.0f}%\n")

    if report["pruned"]:
        out.write("\nPruned unavailable models:\n")
        for p in report["pruned"]:
            out.write(f"  - [{p['tier']}] {p['model']} ({p['bucket']})\n")
    if report["added"]:
        out.write("\nAdded live models:\n")
        for a in report["added"]:
            out.write(f"  + [{a['tier']}] {a['model']} ({a['bucket']})\n")

    out.write("\nRebalanced tiers:\n")
    for tier in TIERS:
        out.write(f"  {tier}:\n")
        for c in report["tiers"][tier]:
            tasks = ",".join(c.get("tasks") or []) or "-"
            floor = f" min>={c['min_bucket_pct']:g}%" if c.get("min_bucket_pct") is not None else ""
            out.write(f"    {c['model']:30s} [{c['bucket']:6s}] weight={c['weight']:.2f}  tasks={tasks}{floor}\n")

    out.write("\nTask bucket preferences:\n")
    for task, pref in report["task_preferences"].items():
        out.write(f"  {task:12s} -> {' > '.join(pref['buckets'])}\n")
    return 0


def _find_real_agy() -> str:
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cand = os.path.join(d, "agy")
        if os.path.isfile(cand) and os.access(cand, os.X_OK) and not _is_self(cand):
            return cand
    return _home(".local", "bin", "agy")


def cmd_install(argv: list[str]) -> int:
    bin_dir = _home("bin")
    force = "--force" in argv
    if "--bin-dir" in argv:
        bin_dir = os.path.expanduser(argv[argv.index("--bin-dir") + 1])
    os.makedirs(bin_dir, exist_ok=True)
    link = os.path.join(bin_dir, "agy")
    me = launcher_path()
    for name in ("agy", "agy-route"):
        target_link = os.path.join(bin_dir, name)
        if os.path.lexists(target_link):
            if os.path.islink(target_link) and os.path.realpath(target_link) in (me, self_path()):
                print(f"ok: {target_link} -> {me} (already installed)")
            elif not force:
                print(f"error: {target_link} exists and is not agy-route; re-run with --force", file=sys.stderr)
                return 1
            else:
                os.unlink(target_link)
        if not os.path.lexists(target_link):
            os.symlink(me, target_link)
            print(f"ok: {target_link} -> {me}")
    os.chmod(me, os.stat(me).st_mode | 0o111)

    cpath = config_path()
    if not os.path.exists(cpath):
        cfg = {k: v for k, v in DEFAULT_CONFIG.items()
               if k not in ("bypass_subcommands", "chain_statusline_timeout_seconds")}
        cfg["real_agy_path"] = _find_real_agy()
        os.makedirs(os.path.dirname(cpath), exist_ok=True)
        with open(cpath, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
        print(f"ok: wrote {cpath} (real_agy_path={cfg['real_agy_path']})")
    else:
        print(f"ok: keeping existing {cpath}")

    path_dirs = os.environ.get("PATH", "").split(os.pathsep)
    print("\nNext steps:")
    if not path_dirs or os.path.realpath(path_dirs[0]) != os.path.realpath(bin_dir):
        print(f"  1. Put {bin_dir} FIRST in PATH (append to the END of ~/.bashrc / ~/.zshrc):")
        print(f'       export PATH="{bin_dir}:$PATH"')
    else:
        print(f"  1. PATH already starts with {bin_dir}")
    print("  2. Enable passive quota telemetry in ~/.gemini/antigravity-cli/settings.json:")
    print(json.dumps({"statusLine": {"type": "command", "command": f"{link} --statusline",
                                     "enabled": True}}, indent=2).replace("\n", "\n       "))
    print("  3. Verify: which -a agy   (wrapper first, real agy second)")
    print("             agy --route-status")
    return 0


def _format_route_help(full: bool = False) -> str:
    tasks = "|".join(TASK_TYPES)
    lines = [
        f"agy-route wrapper options (v{VERSION}):",
        "  --tier low|medium|high              Force complexity tier (stripped before forwarding)",
        f"  --task <category>                   Force task category ({tasks})",
        "  Inline prompt tags                  Prefix prompt with !low, !med, !high, !<task>, or !<tier>:<task>",
        "",
        "agy-route commands (never forwarded to agy):",
        "  --route-status [--probe]            Show quota cache, pacing, cooldowns, routing preview, and recent usage",
        "  --route-stats [--hours N] [--all] [--json]",
        "                                      Show model/pool/tier/task usage distribution",
        "  --route-rebalance [--dry-run] [--no-prune] [--no-probe] [--json]",
        "                                      Query live models + quota and rebalance config.json",
        "  --route-classify TEXT               Show complexity score, task category, and selected model",
        "  --route-probe                       Probe `agy -p /usage` and print raw + parsed output",
        "  --route-install [--bin-dir D] [--force]",
        "                                      Install ~/bin/agy and ~/bin/agy-route symlinks + default config",
        "  --route-help                        Show full agy-route help (flags, commands, env vars)",
        "  --route-version                     Show agy-route version",
    ]
    if full:
        lines = [
            f"agy-route {VERSION} - task-aware, quota-paced model router for Antigravity CLI (agy)",
            "",
            *lines,
            "",
            "Environment variables:",
            "  AGY_ROUTE_DISABLE=1                 Bypass router and pass all arguments straight to real agy",
            "  AGY_ROUTE_DRY_RUN=1                 Print routing decision JSON to stderr without running agy",
            "  AGY_ROUTE_QUIET=1                   Suppress the [agy-route] diagnostic line on stderr",
            f"  AGY_ROUTE_CONFIG                    Override config path (default: {config_path()})",
            f"  AGY_ROUTE_CACHE_DIR                 Override cache dir (default: {cache_dir()})",
        ]
    return "\n".join(lines) + "\n"


def _run_help_with_wrapper_options(real: str, argv: list[str]) -> int:
    import subprocess

    res = subprocess.run([real] + argv)
    try:
        sys.stdout.write("\n" + _format_route_help(full=False))
        sys.stdout.flush()
    except OSError:
        pass
    return res.returncode


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    first = argv[0] if argv else ""
    prog = os.path.basename(sys.argv[0] or "")
    if first == "--route-version":
        print(f"agy-route {VERSION}")
        return 0
    if first == "--route-help" or (prog == "agy-route" and argv in (["--help"], ["-h"])):
        sys.stdout.write(_format_route_help(full=True))
        return 0
    if first == "--route-install":
        return cmd_install(argv[1:])
    cfg = load_config()
    if first == "--statusline":
        return statusline_mode(cfg)
    if first == "--route-classify":
        return cmd_classify(cfg, " ".join(argv[1:]))
    if first == "--route-stats":
        return cmd_stats(cfg, argv[1:])

    real = cfg["real_agy_path"]
    recursion_guard(real)

    if first == "--route-status":
        return cmd_status(cfg, real, force_probe="--probe" in argv[1:])
    if first == "--route-probe":
        return cmd_probe(cfg, real)
    if first == "--route-rebalance":
        return cmd_rebalance(cfg, real, argv[1:])
    if os.environ.get("AGY_ROUTE_DISABLE") or os.environ.get("AGY_ROUTE_PROBING"):
        exec_real(real, argv)
    if argv in (["--help"], ["-h"]):
        return _run_help_with_wrapper_options(real, argv)
    return route(argv, cfg, real)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
