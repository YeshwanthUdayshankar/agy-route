# agy-route

Orchestrator-first quota & complexity router for Antigravity CLI (`agy`).
Implements **SRS-AGY-ROUTE-001 v1.0**.

It sits in front of the real `agy` binary on `$PATH`. Each time you run it, it:

1. sorts the task into `low` / `medium` / `high`,
2. checks how much of the Gemini quota and the Claude/GPT ("3p") quota is left,
3. picks a model: the Orchestrator models while Gemini has quota left, then Claude Sonnet 5.5 or Claude Opus 5.5 once Gemini runs out,
4. replaces itself with the real `agy` (`os.execv`), so you work directly in the normal CLI.

It is a single Python 3.11+ file that uses only the standard library.

| tier   | Gemini available            | Gemini depleted → 3P          |
|--------|-----------------------------|-------------------------------|
| low    | Gemini 4 Hydrogen (low)     | Claude Sonnet 5.5 (low)       |
| medium | Orchestrator (Carbon) (med) | Claude Sonnet 5.5 (medium)    |
| high   | Orchestrator (Neon) (high)  | Claude Opus 5.5 → Sonnet 5.5 (high) |

## Install

```bash
cd /data/projects/agy-route
./agy-route --route-install          # ~/bin/agy -> agy-route, writes ~/.config/agy-route/config.json
echo 'export PATH="$HOME/bin:$PATH"' >> ~/.bashrc   # must be the LAST PATH edit in the file
exec bash
which -a agy                         # TC-01: ~/bin/agy first, ~/.local/bin/agy second
agy --route-probe                    # check that the /usage parser understands your agy output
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
agy -p "design threat model for KubeRay"   # headless, scored -> high
agy -p "!low bash one-liner for disk usage" # inline tag, stripped before forwarding
agy --tier high                        # force a tier (flag is stripped)
agy --model "Gemini 4 Hydrogen"        # explicit model: router bypassed entirely
```

Wrapper-only commands (these are never passed to `agy`):

| command | purpose |
|---|---|
| `agy --route-status [--probe]` | show the quota cache and where each tier would route right now |
| `agy --route-classify "text"`  | show the heuristic score and the reasons behind it |
| `agy --route-probe`            | run `agy -p /usage` and print both the raw and parsed output |
| `agy --route-install [--bin-dir D] [--force]` | create the symlink and the default config |
| `agy --statusline`             | the statusline hook (`agy` calls this itself) |

Environment variables: `AGY_ROUTE_DISABLE=1` (pass everything straight through), `AGY_ROUTE_DRY_RUN=1` (print the routed command, don't run it), `AGY_ROUTE_QUIET=1`, `AGY_ROUTE_CONFIG`, `AGY_ROUTE_CACHE_DIR`.

## Files

| path | role |
|---|---|
| `agy_route.py` | all of the logic |
| `agy-route` | tiny launcher (`python3 -S`, imports the module so its bytecode is cached); symlink this as `~/bin/agy` |
| `~/.config/agy-route/config.json` | configuration (SRS §4.1); see `examples/config.json` |
| `~/.cache/agy-route/quota.json` | quota cache (SRS §4.2), written atomically via `quota.json.tmp.<pid>` + `os.replace` |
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

42 tests: acceptance cases TC-01…TC-08 run end-to-end against a fake `agy` (`tests/fake_agy.py`), plus tests for every FR/NFR and unit tests for the classifier and parsers.
