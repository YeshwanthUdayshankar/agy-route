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
  agy --route-status [--probe] show quota state and per-tier routing
  agy --route-classify TEXT   show the heuristic score for a prompt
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

VERSION = "1.0.0"
TAG = "[agy-route]"
TIERS = ("low", "medium", "high")
BUCKETS = ("gemini", "3p")

# --------------------------------------------------------------------------
# Configuration (SRS §4.1)
# --------------------------------------------------------------------------

DEFAULT_CONFIG: dict = {
    "real_agy_path": "~/.local/bin/agy",
    "cache_ttl_seconds": 300,
    "probe_timeout_seconds": 4,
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
    "--settings", "--tier",
}
HEADLESS_FLAGS = {"-p", "--print", "--prompt"}
INTERACTIVE_PROMPT_FLAGS = {"-i", "--prompt-interactive"}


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


def merge_buckets(base: dict | None, updates: dict, source: str, now: float) -> dict:
    state = {"updated_at": int(now), "source": source, "buckets": {}}
    if base and isinstance(base.get("buckets"), dict):
        state["buckets"] = {k: dict(v) for k, v in base["buckets"].items() if isinstance(v, dict)}
    for bucket, fields in updates.items():
        state["buckets"].setdefault(bucket, {}).update(fields)
    return state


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
    ("gemini", _LazyRe(r"gemini|orchestrator|hydrogen|google")),
    ("3p", _LazyRe(r"(?<![a-z0-9])3p(?![a-z0-9])|third|claude|gpt|anthropic|openai|non.?gemini")),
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
                rm = _RESET_RE.search(ctx)
                if rm:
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
        if b and bucket not in updates:
            updates[bucket] = b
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
# Policy engine (FR-14..FR-16)
# --------------------------------------------------------------------------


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


def select_candidate(tier: str, cfg: dict, state: dict | None,
                     exclude_buckets: set[str] | None = None) -> dict | None:
    now = time.time()
    exclude_buckets = exclude_buckets or set()
    buckets = (state or {}).get("buckets", {})
    for cand in cfg["tiers"][tier]:
        if cand.get("bucket") in exclude_buckets:
            continue
        ok, _ = bucket_status(buckets.get(cand.get("bucket")), cfg, now)
        if ok:
            return cand
    return None


def earliest_reset(cfg: dict, state: dict | None) -> str:
    """Human-readable earliest reset across depleted pools (FR-16)."""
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
# Task complexity classification (FR-9..FR-13)
# --------------------------------------------------------------------------

HIGH_TERMS = [
    "architect", "design", "refactor", "debug", "root cause", "security", "threat model",
    "audit", "optimize", "migrate", "distributed", "deadlock", "race condition",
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


def _term_re(term: str) -> _LazyRe:
    body = r"[\s_-]+".join(re.escape(w) for w in re.split(r"[\s-]+", term))
    return _LazyRe(r"(?<![a-z0-9])" + body, re.I)


HIGH_RES = [(t, _term_re(t)) for t in HIGH_TERMS]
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
    return score, reasons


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


def strip_inline_tag(text: str) -> tuple[str, str | None]:
    m = INLINE_TAG_RE.match(text)
    if not m:
        return text, None
    tag = m.group(1).lower()
    return text[m.end():], ("medium" if tag.startswith("med") else tag)


# --------------------------------------------------------------------------
# Argument parsing (FR-3, FR-10)
# --------------------------------------------------------------------------


class Invocation:
    def __init__(self) -> None:
        self.args: list[str] = []          # forwarded args (with --tier removed)
        self.bypass_reason: str | None = None
        self.headless = False
        self.prompt_index: int | None = None  # index into self.args
        self.interactive_prompt_index: int | None = None
        self.tier_override: str | None = None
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
        if not positional_seen and i == 0 and not a.startswith("-") and a in bypass_subs:
            inv.bypass_reason = f"subcommand {a}"
        if a in BYPASS_FLAGS or a.startswith("--model=") or a.startswith("-m="):
            inv.bypass_reason = inv.bypass_reason or f"flag {a.split('=')[0]}"
        flag = a.split("=", 1)[0]
        if flag in ("--effort",):
            inv.user_effort = True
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


def classify(inv: Invocation, cfg: dict, stdin_text: str | None) -> tuple[str, str, bytes | None]:
    """Resolve the tier. Returns (tier, reason, possibly-rewritten stdin bytes)."""
    c = cfg["classifier"]
    new_stdin = None
    # Inline tag (FR-10) - always stripped, even when --tier also given.
    tag = None
    idx = inv.prompt_index if inv.headless else inv.interactive_prompt_index
    if idx is not None:
        text, tag = strip_inline_tag(_get_prompt(inv, idx))
        if tag:
            _set_prompt(inv, idx, text)
    elif inv.headless and stdin_text:
        text, tag = strip_inline_tag(stdin_text)
        if tag:
            stdin_text = text
            new_stdin = text.encode("utf-8")

    if inv.tier_override:
        return inv.tier_override, "--tier", new_stdin
    if tag:
        return tag, f"!{tag} tag", new_stdin

    if not inv.headless:  # FR-11
        tier = c.get("interactive_default_tier", "medium")
        tier = tier if tier in TIERS else "medium"
        threshold = c.get("git_dirty_file_threshold")
        if isinstance(threshold, int) and threshold >= 0 and tier != "high":
            dirty = git_dirty_count()
            if dirty is not None and dirty > threshold:
                return "high", f"interactive, {dirty} dirty files > {threshold}", new_stdin
        return tier, "interactive default", new_stdin

    prompt = _get_prompt(inv, inv.prompt_index)
    if stdin_text:
        prompt = f"{prompt}\n{stdin_text}" if prompt else stdin_text
    if not prompt.strip():
        return "medium", "empty prompt", new_stdin
    score, reasons = score_prompt(prompt)
    tier = score_to_tier(score)
    reason = f"score={score} ({', '.join(reasons) or 'no signals'})"
    if c.get("ollama_enabled") and -1 <= score <= 1:
        tier = ollama_tiebreak(prompt, cfg)
        reason += f"; ollama -> {tier}"
    return tier, reason, new_stdin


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


def route(argv: list[str], cfg: dict, real: str) -> int:
    inv = parse_invocation(argv, cfg)
    if inv.bypass_reason:
        exec_real(real, inv.args)

    stdin_data = None
    if inv.headless and not inv.stream_json_input:
        stdin_data = _read_piped_stdin()
    stdin_text = stdin_data.decode("utf-8", "replace") if stdin_data else None

    tier, reason, new_stdin = classify(inv, cfg, stdin_text)
    if new_stdin is not None:
        stdin_data = new_stdin

    state, source = get_quota_state(cfg, real)
    if state is None:  # NFR-4
        cand = cfg["tiers"][tier][0]
        log("warning: no quota telemetry (cache + /usage probe failed); using primary candidate")
    else:
        cand = select_candidate(tier, cfg, state)
        if cand is None:  # FR-16
            log(f"all quota pools exhausted (tier={tier} | {fmt_pools(state, cfg)}). "
                f"Earliest reset: {earliest_reset(cfg, state)}", force=True)
            return 1

    cmd = build_cmd(real, cand, inv)
    log(f"tier={tier} | {fmt_pools(state, cfg)} -> {cand['model']} ({cand.get('effort', '-')})")

    if os.environ.get("AGY_ROUTE_DRY_RUN"):
        sys.stderr.write(json.dumps({
            "tier": tier, "reason": reason, "quota_source": source, "model": cand["model"],
            "bucket": cand.get("bucket"), "effort": cand.get("effort"), "cmd": cmd,
            "headless": inv.headless,
        }) + "\n")
        return 0

    if not inv.headless:
        exec_real(real, cmd[1:])  # FR-4: process replacement

    # FR-17: headless supervision with one failover retry.
    can_replay = stdin_data is not None or sys.stdin is None or _stdin_is_tty()
    rc, err = run_supervised(cmd, stdin_data)
    if rc == 0 or not QUOTA_ERR_RE.search(err.decode("utf-8", "replace")):
        return rc
    failed = cand.get("bucket")
    log(f"quota/rate-limit error on {failed} bucket ({cand['model']}); marking it 0.0%")
    now = time.time()
    state = merge_buckets(read_cache() or state, {
        failed: {"weekly_remaining_pct": 0.0, "five_hour_remaining_pct": 0.0},
    }, "429", now)
    write_cache(state)
    if not can_replay:
        log("cannot replay consumed stdin; not retrying")
        return rc
    alt = select_candidate(tier, cfg, state, exclude_buckets={failed})
    if alt is None:
        log(f"no alternate pool available. Earliest reset: {earliest_reset(cfg, state)}", force=True)
        return rc
    cmd = build_cmd(real, alt, inv)
    log(f"retry: tier={tier} | {fmt_pools(state, cfg)} -> {alt['model']} ({alt.get('effort', '-')})")
    rc, _ = run_supervised(cmd, stdin_data)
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


def cmd_status(cfg: dict, real: str, force_probe: bool) -> int:
    state, source = get_quota_state(cfg, real, force_probe=force_probe)
    now = time.time()
    out = sys.stdout
    out.write(f"agy-route {VERSION}\nconfig: {config_path()}\ncache:  {quota_path()} "
              f"(source={source}")
    if state:
        out.write(f", age={int(now - state.get('updated_at', now))}s")
    out.write(")\nreal agy: " + real + "\n\n")
    for name in BUCKETS:
        b = (state or {}).get("buckets", {}).get(name)
        if not isinstance(b, dict):
            out.write(f"  {name:7s} no data\n")
            continue
        ok, blocking = bucket_status(b, cfg, now)
        five = "disabled" if b.get("five_hour_disabled") else f"{b.get('five_hour_remaining_pct', '?')}%"
        out.write(f"  {name:7s} weekly={b.get('weekly_remaining_pct', '?')}% "
                  f"({b.get('weekly_reset_text', '-')})  5h={five}  "
                  f"{'OK' if ok else 'DEPLETED: ' + ','.join(blocking)}\n")
    out.write("\n")
    for tier in TIERS:
        cand = select_candidate(tier, cfg, state) if state else cfg["tiers"][tier][0]
        dest = f"{cand['model']} ({cand.get('effort')})" if cand else \
            f"BLOCKED (earliest reset: {earliest_reset(cfg, state)})"
        out.write(f"  {tier:6s} -> {dest}\n")
    return 0


def cmd_classify(cfg: dict, text: str) -> int:
    text, tag = strip_inline_tag(text)
    score, reasons = score_prompt(text)
    tier = tag or score_to_tier(score)
    if not tag and cfg["classifier"].get("ollama_enabled") and -1 <= score <= 1:
        tier = ollama_tiebreak(text, cfg)
        reasons.append(f"ollama -> {tier}")
    print(json.dumps({"tier": tier, "score": score, "tag": tag, "reasons": reasons}, indent=2))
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
    if os.path.lexists(link):
        if os.path.islink(link) and os.path.realpath(link) in (me, self_path()):
            print(f"ok: {link} -> {me} (already installed)")
        elif not force:
            print(f"error: {link} exists and is not agy-route; re-run with --force", file=sys.stderr)
            return 1
        else:
            os.unlink(link)
    if not os.path.lexists(link):
        os.symlink(me, link)
        print(f"ok: {link} -> {me}")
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


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    first = argv[0] if argv else ""
    if first == "--route-version":
        print(f"agy-route {VERSION}")
        return 0
    if first == "--route-install":
        return cmd_install(argv[1:])
    cfg = load_config()
    if first == "--statusline":
        return statusline_mode(cfg)
    if first == "--route-classify":
        return cmd_classify(cfg, " ".join(argv[1:]))

    real = cfg["real_agy_path"]
    recursion_guard(real)

    if first == "--route-status":
        return cmd_status(cfg, real, force_probe="--probe" in argv[1:])
    if first == "--route-probe":
        return cmd_probe(cfg, real)
    if os.environ.get("AGY_ROUTE_DISABLE") or os.environ.get("AGY_ROUTE_PROBING"):
        exec_real(real, argv)
    return route(argv, cfg, real)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
