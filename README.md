# agy-route

Task-aware, quota-paced model router for Antigravity CLI (`agy`).
Implements **SRS-AGY-ROUTE-001 v1.0** with task-affinity and quota-paced distribution extensions (**v1.1**).

It sits in front of the real `agy` binary on `$PATH`. Each time you run it, it:

1. classifies the task by **complexity tier** (`low` / `medium` / `high`) and **task category** (`architecture`, `security`, `debug`, `coding`, `review`, `research`, `quick`, `general`),
2. checks how much of the Gemini quota and the Claude/GPT ("3p") quota is left — along with their reset-window pacing and any active per-model cooldowns,
3. selects a model using **task affinity**, **quota pacing & reserve floors**, and **weighted usage balancing** across models (or strict Orchestrator-first priority with `"strategy": "priority"`),
4. records the routing decision locally for distribution stats, and replaces itself with the real `agy` (`os.execv`) so you work directly in the normal CLI.

It is a single Python 3.11+ file that uses only the standard library.

Default SRS v1.0 tiers (kept for backward compatibility; see `examples/config.json` for a multi-model slug setup with task affinity, weights, and reserves):

| tier   | Gemini available            | Gemini depleted → 3P          |
|--------|-----------------------------|-------------------------------|
| low    | Gemini 4 Hydrogen (low)     | Claude Sonnet 5.5 (low)       |
| medium | Orchestrator (Carbon) (med) | Claude Sonnet 5.5 (medium)    |
| high   | Orchestrator (Neon) (high)  | Claude Opus 5.5 → Sonnet 5.5 (high) |

## Install

```bash
cd /data/projects/agy-route
./agy-route --route-install          # installs ~/bin/agy and ~/bin/agy-route, writes ~/.config/agy-route/config.json
echo 'export PATH="$HOME/bin:$PATH"' >> ~/.bashrc   # must be the LAST PATH edit in the file
exec bash
which -a agy                         # TC-01: ~/bin/agy first, ~/.local/bin/agy second
agy --route-probe                    # check that the /usage parser understands your agy output
agy --route-rebalance                # sync live models + remaining quota into config.json
```

Turn on passive quota telemetry (FR-5) in `~/.gemini/antigravity-cli/settings.json`:

```json
{
  "statusLine": { "type": "command", "command": "/home/yesh/bin/agy --statusline", "enabled": true }
}
```

To keep an existing statusline script, set `chain_statusline_cmd` in the config (FR-6). agy-route updates the quota cache, then passes stdin through to that script unchanged and prints its output.

## Usage

```bash
agy                                    # interactive, routed at interactive_default_tier (medium)
agy -p "design threat model for KubeRay"   # headless, scored -> high, task=architecture/security
agy -p "!low bash one-liner for disk usage" # inline tier tag, stripped before forwarding
agy -p "!coding implement rate limiter"    # inline task tag, stripped before forwarding
agy -p "!high:security audit auth flow"    # combined tier + task tag
agy --tier high --task debug           # force tier and/or task (flags are stripped)
agy --model "Gemini 4 Hydrogen"        # explicit model: router bypassed entirely
agy --route-rebalance --dry-run        # preview model/quota rebalance before updating config.json
agy --route-stats                      # view recent pool/model/tier/task usage distribution
```

Wrapper-only commands (these are never passed to `agy`):

| command | purpose |
|---|---|
| `agy --route-status [--probe]` | show quota cache, reset pacing, cooldowns, per-tier/task routing, and recent usage |
| `agy --route-stats [--hours N] [--all] [--json]` | show usage distribution by pool, model, tier, and task category |
| `agy --route-rebalance [--dry-run] [--no-prune] [--no-probe] [--json]` | query live `agy models` and `/usage` quota, then rebalance `config.json` tiers, weights, and task preferences |
| `agy --route-classify "text"`  | show complexity score, tier, task category, and selected model |
| `agy --route-probe`            | run `agy -p /usage` and print both the raw and parsed output |
| `agy --route-install [--bin-dir D] [--force]` | create the `agy` and `agy-route` symlinks and the default config |
| `agy --route-help` / `agy-route --help` | show full `agy-route` help (`agy --help` also appends wrapper options below `agy`'s help) |
| `agy --statusline`             | the statusline hook (`agy` calls this itself) |

Environment variables: `AGY_ROUTE_DISABLE=1` (pass everything straight through), `AGY_ROUTE_DRY_RUN=1` (print the routed command, don't run it), `AGY_ROUTE_QUIET=1`, `AGY_ROUTE_CONFIG`, `AGY_ROUTE_CACHE_DIR`.

## Task-based & quota-paced distribution

See `examples/config.json` for a full model-slug configuration. Under `"routing"`:

- **`strategy`**: `"balanced"` (default) enables task-affinity, quota pacing, reserve floors, and weighted usage balancing; `"priority"` uses strict SRS v1.0 sequential order.
- **Task affinity**: prompts are categorized into `architecture`, `security`, `debug`, `coding`, `review`, `research`, `quick`, or `general`. Tag candidates with `"tasks": [...]` and/or set `"routing.task_preferences"` to steer each task category to its best-fit models.
- **Quota pacing & reserves**: compares remaining quota against reset-window time (`pace = remaining_frac / time_remaining_frac`) to shift traffic away from fast-burning pools and consume surplus pools before they expire. `reserve_for_high_pct` (default `15%`) and per-candidate `min_bucket_pct` protect scarce quota for `high`-tier / expensive models.
- **Weighted usage balancing**: add `"weight"` to candidates within a tier (including multiple models in the same pool, e.g. `gpt-oss-120b-medium` + `claude-sonnet-5-5-medium`) so traffic is distributed smoothly according to recent `history.jsonl` counts.
- **Per-model cooldowns**: with `"cooldown_scope": "auto"` (default) or `"model"`, a 429 cools down the failing model (`model_cooldown_seconds`) and fails over to sibling models in the same pool before marking the entire pool depleted.
- **Sticky resume & idle/pre-switch compaction**:
  - `sticky_resume: true` (default) omits `--model` on `-c`/`--continue`/`-r`/`--resume`/`--conversation` so `agy` stays on the conversation's existing model and preserves its prompt/KV cache (only switching if you explicitly pass `--tier`/`--task`/`!tag` or the session's previous pool/model is depleted or in cooldown).
  - `idle_resume_warn_minutes: 60` (set `0` to disable) prints a cold-cache `/compact` reminder when resuming a session idle longer than the threshold.
  - `auto_compact_on_switch: false` (opt-in; timeout `compact_timeout_seconds: 30`) automatically runs headless `/compact` before switching models on a resumed session (using the previous model's warm cache when still available, else the new model; fails open if compaction errors).
- **Auto-rebalance (`--route-rebalance`)**: queries live `agy models` and `/usage` quota, prunes unavailable models (unless `--no-prune`), adds available pool siblings, recalculates tier weights and `task_preferences` from remaining quota & reset pacing, and atomically updates `config.json` (use `--dry-run` to preview).

## Files

| path | role |
|---|---|
| `agy_route.py` | all of the logic |
| `agy-route` | tiny launcher (`python3 -S`, imports the module so its bytecode is cached); symlinked as `~/bin/agy` and `~/bin/agy-route` |
| `~/.config/agy-route/config.json` | configuration (SRS §4.1); see `examples/config.json` |
| `~/.cache/agy-route/quota.json` | quota cache + active per-model cooldowns, written atomically via `quota.json.tmp.<pid>` + `os.replace` |
| `~/.cache/agy-route/history.jsonl` | bounded local routing telemetry used for usage balancing and `--route-stats` |
| `~/.cache/agy-route/last_statusline.json` | the last raw statusline payload, for debugging the schema |

## Requirement traceability

| ID | Where |
|---|---|
| FR-1 | `--route-install` symlink + PATH instructions |
| FR-2 | `recursion_guard()`: `os.path.samefile` against the module, the launcher and `argv[0]`; exits 2 |
| FR-3 | `parse_invocation()`: `--model`/`-m`/`--model=`/help/version flags and the `bypass_subcommands` list |
| FR-4 | `exec_real()` → `os.execv` |
| FR-5/6 | `statusline_mode()`, `parse_statusline_payload()` |
| FR-7 | `probe_usage()`, `parse_usage_text()`, `cache_is_fresh()` (TTL + past-reset check) |
| FR-8 | `write_cache()` |
| FR-9..12 | `classify()`, `score_prompt()`, `strip_inline_tag()`, `git_dirty_count()` |
| FR-13 | `ollama_tiebreak()` (400 ms timeout, falls back to `medium`) |
| FR-14..16 | `bucket_status()`, `select_candidate()`, `earliest_reset()` |
| FR-17 | `run_supervised()` + retry in `route()` |
| NFR-3 | all diagnostics go through `log()` → stderr |
| NFR-4 | `route()`: if there is no state, use the tier's primary candidate |

## Design notes and deviations

- **The scorer counts each matching keyword once.** That is the only reading that satisfies TC-03 (`design` + `threat model` = +6, −2 for a short prompt → high).
- **Security vocabulary counts as the `security` keyword.** Terms like JWT, SPIFFE, OAuth, TLS and CVE add +3 once. Without this, TC-04 (`audit SPIFFE JWT validation`) would score +1 (medium) and route to Sonnet instead of the expected Opus. TC-08 (`refactor module`) still scores medium → Sonnet, as the spec expects.
- **The statusline and `/usage` formats are not fully documented.** Both parsers are tolerant of different layouts:
  - The statusline parser finds any object with a remaining or used percentage or fraction. It works out the pool (gemini / 3p) and the window (5h / weekly) from the surrounding keys. If the payload doesn't name a pool, it uses the active model.
  - Run `agy --route-probe` and look at `last_statusline.json` to confirm they match your agy build.
- **Extra bypass subcommands.** `bypass_subcommands` includes the SRS list plus other non-inference agy 1.5.x subcommands (`changelog`, `conversations`, `plugins`, `acp`, …). You can change the list in the config.
- **Expired windows count as available.** A window whose recorded reset time has passed is treated as 100% until the next probe. A stale cache is still used if the probe fails.
- **The headless retry is skipped when stdin can't be replayed.** This applies to `--input-format stream-json`, where stdin has already been consumed.
- **Latency (NFR-1).** Measured on this machine with a warm cache:
  - module import + routing inside the script: about 9 ms (routing alone is about 0.03 ms);
  - including the CPython interpreter start-up: about 17 ms end to end.
  - A Go build is the SRS option for getting the whole process under 10 ms.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

76 tests: acceptance cases TC-01…TC-08 run end-to-end against a fake `agy` (`tests/fake_agy.py`), plus tests for task classification, quota-paced balancing, weighted distribution, per-model cooldowns, sticky resume, idle-resume hints & pre-switch compaction, routing stats, config rebalancing (`--route-rebalance`), help output, every FR/NFR, and parsers.
