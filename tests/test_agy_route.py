#!/usr/bin/env python3
"""agy-route acceptance + unit tests (SRS-AGY-ROUTE-001 §5). Stdlib unittest only.

Run:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WRAPPER = os.path.join(ROOT, "agy_route.py")
LAUNCHER = os.path.join(ROOT, "agy-route")
FAKE = os.path.join(HERE, "fake_agy.py")

spec = importlib.util.spec_from_file_location("agy_route", WRAPPER)
ar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ar)  # type: ignore[union-attr]

USAGE_TEXT = """\
Usage & Quotas

GEMINI MODELS
  5-hour limit      Disabled
  Weekly limit      0.00% remaining      Resets in 3d 22h 7m

CLAUDE AND GPT MODELS
  5-hour limit      100.00% remaining
  Weekly limit      100.00% remaining    Quota available
"""


def bucket(weekly: float, five: float = 100.0, disabled: bool = False, **extra) -> dict:
    b = {"weekly_remaining_pct": weekly, "weekly_reset_text": "1d 2h 3m",
         "five_hour_remaining_pct": five, "five_hour_disabled": disabled}
    b.update(extra)
    return b


class Env(unittest.TestCase):
    """Isolated config/cache/fake-agy sandbox per test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agy-route-test-")
        self.realdir = os.path.join(self.tmp, "real")
        os.makedirs(self.realdir)
        self.real = os.path.join(self.realdir, "agy")
        shutil.copy(FAKE, self.real)
        os.chmod(self.real, 0o755)
        self.cache = os.path.join(self.tmp, "cache")
        self.cfg_path = os.path.join(self.tmp, "config.json")
        self.log = os.path.join(self.tmp, "calls.jsonl")
        self.work = os.path.join(self.tmp, "work")  # not a git repo
        os.makedirs(self.work)
        self.write_config({})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, overrides: dict):
        cfg = {"real_agy_path": self.real}
        cfg.update(overrides)
        with open(self.cfg_path, "w") as fh:
            json.dump(cfg, fh)

    def write_quota(self, gemini: dict | None, p3: dict | None, age: int = 0):
        buckets = {}
        if gemini is not None:
            buckets["gemini"] = gemini
        if p3 is not None:
            buckets["3p"] = p3
        os.makedirs(self.cache, exist_ok=True)
        with open(os.path.join(self.cache, "quota.json"), "w") as fh:
            json.dump({"updated_at": int(time.time()) - age, "source": "test", "buckets": buckets}, fh)

    def read_quota(self) -> dict:
        with open(os.path.join(self.cache, "quota.json")) as fh:
            return json.load(fh)

    def run_agy(self, *args, env: dict | None = None, stdin: str | None = None,
                exe: str = WRAPPER) -> subprocess.CompletedProcess:
        e = dict(os.environ)
        for k in list(e):
            if k.startswith("AGY_ROUTE_") or k.startswith("FAKE_AGY_"):
                del e[k]
        e.update({"AGY_ROUTE_CONFIG": self.cfg_path, "AGY_ROUTE_CACHE_DIR": self.cache,
                  "FAKE_AGY_LOG": self.log})
        e.update(env or {})
        return subprocess.run(
            [sys.executable, exe, *args] if exe.endswith(".py") else [exe, *args],
            input=stdin if stdin is not None else "", capture_output=True, text=True,
            env=e, cwd=self.work, timeout=30,
        )

    def calls(self) -> list[dict]:
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    def last_argv(self) -> list[str]:
        c = [x for x in self.calls() if x["argv"][:2] != ["-p", "/usage"]]
        self.assertTrue(c, "real agy was never invoked")
        return c[-1]["argv"]

    def model_effort(self, argv: list[str]) -> tuple[str, str | None]:
        m = argv[argv.index("--model") + 1]
        e = argv[argv.index("--effort") + 1] if "--effort" in argv else None
        return m, e


class AcceptanceTests(Env):
    # TC-01 ------------------------------------------------------------------
    def test_tc01_path_precedence(self):
        bindir = os.path.join(self.tmp, "bin")
        r = self.run_agy("--route-install", "--bin-dir", bindir)
        self.assertEqual(r.returncode, 0, r.stderr)
        link = os.path.join(bindir, "agy")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.realpath(link), os.path.realpath(LAUNCHER))
        out = subprocess.run(["bash", "-c", "which -a agy"], capture_output=True, text=True,
                             env={"PATH": f"{bindir}:{self.realdir}:/usr/bin:/bin"}).stdout.split()
        self.assertEqual(out[:2], [link, self.real])

    # TC-02 ------------------------------------------------------------------
    def test_tc02_interactive_medium_gemini_available(self):
        self.write_quota(bucket(50), bucket(100))
        r = self.run_agy()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.last_argv(), ["--model", "Orchestrator (Carbon)", "--effort", "medium"])
        self.assertIn("tier=medium", r.stderr)
        self.assertIn("-> Orchestrator (Carbon) (medium)", r.stderr)

    # TC-03 ------------------------------------------------------------------
    def test_tc03_headless_high_gemini_available(self):
        self.write_quota(bucket(50), bucket(100))
        r = self.run_agy("-p", "design threat model for KubeRay")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Orchestrator (Neon)", "high"))
        self.assertEqual(self.last_argv()[-2:], ["-p", "design threat model for KubeRay"])

    # TC-04 ------------------------------------------------------------------
    def test_tc04_gemini_depleted_high(self):
        self.write_quota(bucket(0.0, 0.0, disabled=True), bucket(100))
        r = self.run_agy("-p", "audit SPIFFE JWT validation")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Claude Opus 5.5", "high"))
        self.assertIn("tier=high | gemini=0.0% 3p=100.0% -> Claude Opus 5.5 (high)", r.stderr)

    # TC-05 ------------------------------------------------------------------
    def test_tc05_low_tag_gemini_depleted(self):
        self.write_quota(bucket(0.0), bucket(100))
        r = self.run_agy("-p", "!low bash one-liner for disk usage")
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = self.last_argv()
        self.assertEqual(self.model_effort(argv), ("Claude Sonnet 5.5", "low"))
        self.assertEqual(argv[-1], "bash one-liner for disk usage")

    # TC-06 ------------------------------------------------------------------
    def test_tc06_explicit_model_bypass(self):
        self.write_quota(bucket(0.0), bucket(0.0))  # would otherwise fast-fail
        r = self.run_agy("--model", "Gemini 4 Hydrogen", "-p", "hi")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.last_argv(), ["--model", "Gemini 4 Hydrogen", "-p", "hi"])
        self.assertNotIn("[agy-route]", r.stderr)

    def test_tc06_model_equals_bypass(self):
        r = self.run_agy("--model=Claude Opus 5.5")
        self.assertEqual(self.last_argv(), ["--model=Claude Opus 5.5"])

    # TC-07 ------------------------------------------------------------------
    def test_tc07_all_pools_exhausted(self):
        now = int(time.time())
        self.write_quota(bucket(0.0, weekly_reset_at=now + 3 * 86400),
                         bucket(0.0, weekly_reset_at=now + 3600 + 150))
        r = self.run_agy()
        self.assertEqual(r.returncode, 1)
        self.assertIn("Earliest reset: 3p in 1h 2m", r.stderr)
        self.assertEqual(self.calls(), [])  # agy never launched
        self.assertEqual(r.stdout, "")

    # TC-08 ------------------------------------------------------------------
    def test_tc08_headless_429_failover(self):
        self.write_quota(bucket(80), bucket(100))
        r = self.run_agy("-p", "refactor module",
                         env={"FAKE_AGY_429_MODELS": "Orchestrator (Carbon)"})
        self.assertEqual(r.returncode, 0, r.stderr)
        models = [self.model_effort(c["argv"])[0] for c in self.calls()]
        self.assertEqual(models, ["Orchestrator (Carbon)", "Claude Sonnet 5.5"])
        self.assertEqual(self.read_quota()["buckets"]["gemini"]["weekly_remaining_pct"], 0.0)
        self.assertIn("fake-agy response model=Claude Sonnet 5.5", r.stdout)
        self.assertIn("429", r.stderr)  # child stderr is passed through

    def test_429_mark_expires(self):
        self.write_quota(bucket(80), bucket(100))
        self.run_agy("-p", "refactor module",
                     env={"FAKE_AGY_429_MODELS": "Orchestrator (Carbon)"})
        g = self.read_quota()["buckets"]["gemini"]
        now = time.time()
        for key in ("weekly_reset_at", "five_hour_reset_at"):
            self.assertGreater(g[key], now)
            self.assertLess(g[key], now + 901)

    def test_stale_exhausted_cache_fails_open(self):
        # Poisoned cache from an old 429 (no reset times) + failing probe.
        self.write_config({"probe_timeout_seconds": 0.5})
        self.write_quota({"weekly_remaining_pct": 0.0},
                         {"weekly_remaining_pct": 0.0, "five_hour_remaining_pct": 0.0},
                         age=10_000)
        r = self.run_agy("-p", "x", env={"FAKE_AGY_SLEEP": "5"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("stale cache says all pools exhausted", r.stderr)
        self.assertNotIn("all quota pools exhausted", r.stderr)


class TabularUsageTests(unittest.TestCase):
    RAW = (
        "Gemini Models\tWeekly Limit Remaining\t0%\t2026-12-03T14:30:11Z\n"
        "Gemini Models\tFive Hour Limit Remaining\tdisabled\n"
        "Claude and GPT models\tWeekly Limit Remaining\t7%\t2026-12-06T16:25:06Z\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t81%\t2026-11-30T18:36:28Z\n"
    )

    def test_tabular_rows_merge_and_iso_resets(self):
        now = 1796045200.0  # 2026-11-30T13:26:40Z
        u = ar.parse_usage_text(self.RAW, now)
        g, p = u["gemini"], u["3p"]
        self.assertEqual(g["weekly_remaining_pct"], 0.0)
        self.assertEqual(g["weekly_reset_at"], 1796308211)
        self.assertTrue(g["five_hour_disabled"])
        self.assertEqual(p["weekly_remaining_pct"], 7.0)
        self.assertEqual(p["weekly_reset_at"], 1796574306)
        self.assertEqual(p["five_hour_remaining_pct"], 81.0)
        self.assertFalse(p["five_hour_disabled"])
        self.assertEqual(p["five_hour_reset_at"], 1796063788)


class FunctionalTests(Env):
    def test_fr2_recursion_guard(self):
        self.write_config({"real_agy_path": WRAPPER})
        r = self.run_agy("-p", "hi")
        self.assertEqual(r.returncode, 2)
        self.assertIn("resolves to agy-route itself", r.stderr)

    def test_fr2_recursion_guard_via_symlink(self):
        link = os.path.join(self.tmp, "agy-link")
        os.symlink(WRAPPER, link)
        self.write_config({"real_agy_path": link})
        self.assertEqual(self.run_agy().returncode, 2)

    def test_fr3_subcommand_and_help_bypass(self):
        for args in (["models"], ["mcp", "list"], ["--help"], ["-v"], ["update"]):
            r = self.run_agy(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.last_argv(), args)

    def test_fr3_prompt_word_is_not_a_subcommand(self):
        self.write_quota(bucket(50), bucket(100))
        self.run_agy("-p", "help")
        self.assertIn("--model", self.last_argv())

    def test_fr10_tier_flag_stripped(self):
        self.write_quota(bucket(50), bucket(100))
        self.run_agy("--tier", "high", "-p", "fix typo")
        argv = self.last_argv()
        self.assertNotIn("--tier", argv)
        self.assertEqual(self.model_effort(argv), ("Orchestrator (Neon)", "high"))
        self.run_agy("--tier=low")
        self.assertEqual(self.model_effort(self.last_argv()), ("Gemini 4 Hydrogen", "low"))

    def test_fr10_bad_tier(self):
        self.assertEqual(self.run_agy("--tier", "huge").returncode, 2)

    def test_user_effort_preserved(self):
        self.write_quota(bucket(50), bucket(100))
        self.run_agy("--effort", "max", "-p", "design a system")
        argv = self.last_argv()
        self.assertEqual(argv.count("--effort"), 1)
        self.assertEqual(argv[argv.index("--effort") + 1], "max")

    def test_fr11_git_dirty_escalation(self):
        if not shutil.which("git"):
            self.skipTest("git missing")
        g = lambda *a: subprocess.run(["git", *a], cwd=self.work, capture_output=True, check=True)
        g("init", "-q")
        for i in range(3):
            with open(os.path.join(self.work, f"f{i}"), "w") as fh:
                fh.write("a")
        g("add", ".")
        g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
        for i in range(3):
            with open(os.path.join(self.work, f"f{i}"), "w") as fh:
                fh.write("b")
        self.write_quota(bucket(50), bucket(100))
        self.write_config({"classifier": {"git_dirty_file_threshold": 2}})
        self.run_agy()
        self.assertEqual(self.model_effort(self.last_argv()), ("Orchestrator (Neon)", "high"))
        self.write_config({"classifier": {"git_dirty_file_threshold": 5}})
        self.run_agy()
        self.assertEqual(self.model_effort(self.last_argv()), ("Orchestrator (Carbon)", "medium"))

    def test_fr12_piped_stdin_classified_and_forwarded(self):
        self.write_quota(bucket(50), bucket(100))
        self.run_agy("-p", stdin="!high please look at this\n")
        call = self.calls()[-1]
        self.assertEqual(self.model_effort(call["argv"]), ("Orchestrator (Neon)", "high"))
        self.assertEqual(call["stdin"], "please look at this\n")

    def test_fr14_five_hour_window_blocks_unless_disabled(self):
        self.write_quota(bucket(90, five=1.0), bucket(100))
        self.run_agy("-p", "fix typo")
        self.assertEqual(self.model_effort(self.last_argv())[0], "Claude Sonnet 5.5")
        self.write_quota(bucket(90, five=0.0, disabled=True), bucket(100))
        self.run_agy("-p", "fix typo")
        self.assertEqual(self.model_effort(self.last_argv())[0], "Gemini 4 Hydrogen")

    def test_fr7_cold_start_probe(self):
        r = self.run_agy("-p", "audit JWT auth flow", env={"FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[0]["argv"], ["-p", "/usage"])
        self.assertEqual(self.model_effort(self.last_argv())[0], "Claude Opus 5.5")
        q = self.read_quota()
        self.assertEqual(q["source"], "probe")
        self.assertEqual(q["buckets"]["gemini"]["weekly_remaining_pct"], 0.0)
        self.assertTrue(q["buckets"]["gemini"]["five_hour_disabled"])
        self.assertEqual(q["buckets"]["gemini"]["weekly_reset_text"], "3d 22h 7m")
        self.assertEqual(q["buckets"]["3p"]["weekly_reset_text"], "Quota available")

    def test_fr7_stale_cache_triggers_probe(self):
        self.write_quota(bucket(50), bucket(100), age=10_000)
        self.run_agy("-p", "x", env={"FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertEqual(self.calls()[0]["argv"], ["-p", "/usage"])

    def test_fr7_past_reset_triggers_probe(self):
        self.write_quota(bucket(0, weekly_reset_at=int(time.time()) - 5), bucket(100))
        self.run_agy("-p", "x", env={"FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertEqual(self.calls()[0]["argv"], ["-p", "/usage"])

    def test_fr7_probe_timeout_and_nfr4_degradation(self):
        self.write_config({"probe_timeout_seconds": 0.5})
        t0 = time.time()
        r = self.run_agy("-p", "design a distributed cache", env={"FAKE_AGY_SLEEP": "5", "FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertLess(time.time() - t0, 4)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("timed out", r.stderr)
        self.assertIn("using primary candidate", r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Orchestrator (Neon)", "high"))

    def test_fr8_atomic_write_leaves_no_tmp(self):
        self.run_agy("--statusline", stdin=json.dumps(
            {"quota": {"gemini": {"weekly": {"remaining_fraction": 0.5}}}}))
        self.assertEqual(sorted(os.listdir(self.cache)), ["last_statusline.json", "quota.json"])

    def test_fr5_statusline_updates_cache(self):
        payload = {
            "model": {"display_name": "Claude Opus 5.5"},
            "quotas": [
                {"bucket": "gemini", "window": "weekly", "remaining_fraction": 0.0,
                 "reset_in_seconds": 3600},
                {"bucket": "gemini", "window": "5h", "disabled": True},
                {"bucket": "3p", "window": "weekly", "remaining_fraction": 0.75},
                {"bucket": "3p", "window": "5h", "remaining_fraction": 0.4},
            ],
        }
        r = self.run_agy("--statusline", stdin=json.dumps(payload))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("G 0%", r.stdout)
        b = self.read_quota()["buckets"]
        self.assertEqual(b["gemini"]["weekly_remaining_pct"], 0.0)
        self.assertTrue(b["gemini"]["five_hour_disabled"])
        self.assertEqual(b["3p"]["weekly_remaining_pct"], 75.0)
        self.assertEqual(b["3p"]["five_hour_remaining_pct"], 40.0)
        self.assertEqual(self.read_quota()["source"], "statusline")

    def test_fr5_statusline_rate_limits_shape_uses_model_bucket(self):
        payload = {"model": {"display_name": "Orchestrator (Neon)"},
                   "rate_limits": {"five_hour": {"used_percentage": 42.0},
                                   "seven_day": {"used_percentage": 99.0,
                                                 "resets_at": int(time.time()) + 7200}}}
        self.run_agy("--statusline", stdin=json.dumps(payload))
        g = self.read_quota()["buckets"]["gemini"]
        self.assertEqual(g["five_hour_remaining_pct"], 58.0)
        self.assertEqual(g["weekly_remaining_pct"], 1.0)
        self.assertEqual(g["weekly_reset_text"], "1h 59m")

    def test_fr5_garbage_payload_is_harmless(self):
        r = self.run_agy("--statusline", stdin="not json{")
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.cache, "quota.json")))

    def test_fr6_statusline_chaining(self):
        self.write_config({"chain_statusline_cmd": "tr a-z A-Z"})
        raw = '{"hello": "world"}'
        r = self.run_agy("--statusline", stdin=raw)
        self.assertEqual(r.stdout, raw.upper())

    def test_nfr3_stdout_clean_in_headless(self):
        self.write_quota(bucket(50), bucket(100))
        r = self.run_agy("-p", "fix typo")
        self.assertEqual(r.stdout, "fake-agy response model=Gemini 4 Hydrogen\n")
        self.assertIn("[agy-route] tier=low", r.stderr)

    def test_disable_env_passthrough(self):
        r = self.run_agy("-p", "x", env={"AGY_ROUTE_DISABLE": "1"})
        self.assertEqual(self.last_argv(), ["-p", "x"])

    def test_launcher_via_symlink(self):
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        link = os.path.join(bindir, "agy")
        os.symlink(LAUNCHER, link)
        self.write_quota(bucket(0), bucket(100))
        r = self.run_agy("-p", "fix typo", exe=link)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Claude Sonnet 5.5", "low"))
        self.write_config({"real_agy_path": link})
        self.assertEqual(self.run_agy("-p", "x", exe=link).returncode, 2)

    def test_route_status(self):
        self.write_quota(bucket(0), bucket(100))
        r = self.run_agy("--route-status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("high   -> Claude Opus 5.5 (high)", r.stdout)


class ClassifierUnitTests(unittest.TestCase):
    def tier(self, text):
        return ar.score_to_tier(ar.score_prompt(text)[0])

    def test_spec_examples(self):
        self.assertEqual(self.tier("design threat model for KubeRay"), "high")
        self.assertEqual(self.tier("audit SPIFFE JWT validation"), "high")
        self.assertEqual(self.tier("refactor module"), "medium")
        self.assertEqual(self.tier("fix typo in README"), "low")
        self.assertEqual(self.tier("write a commit message"), "low")

    def test_long_and_trace(self):
        trace = 'Traceback (most recent call last):\n  File "x.py", line 3, in <module>\nValueError: bad'
        self.assertEqual(ar.score_prompt(trace)[0], 2)
        self.assertEqual(self.tier("debug this deadlock\n" + "x" * 700), "high")

    def test_score_mapping(self):
        self.assertEqual([ar.score_to_tier(s) for s in (-5, -2, -1, 0, 2, 3, 9)],
                         ["low", "low", "medium", "medium", "medium", "high", "high"])

    def test_inline_tags(self):
        self.assertEqual(ar.strip_inline_tag("!med do it"), ("do it", "medium"))
        self.assertEqual(ar.strip_inline_tag("  !HIGH: x"), ("x", "high"))
        self.assertEqual(ar.strip_inline_tag("say !low"), ("say !low", None))

    def test_ollama_unreachable_falls_back_to_medium(self):
        cfg = json.loads(json.dumps(ar.DEFAULT_CONFIG))
        cfg["classifier"]["ollama_url"] = "http://127.0.0.1:9/api/generate"
        t0 = time.time()
        self.assertEqual(ar.ollama_tiebreak("anything", cfg), "medium")
        self.assertLess(time.time() - t0, 1.0)

    def test_warm_classification_under_1ms(self):
        text = "please refactor the payment service and add tests for the retry logic"
        t0 = time.perf_counter()
        for _ in range(200):
            ar.score_prompt(text)
        self.assertLess((time.perf_counter() - t0) / 200, 0.001)


class ParserUnitTests(unittest.TestCase):
    def test_usage_text(self):
        u = ar.parse_usage_text("\x1b[1m" + USAGE_TEXT + "\x1b[0m", 1000.0)
        self.assertEqual(u["gemini"]["weekly_remaining_pct"], 0.0)
        self.assertEqual(u["gemini"]["weekly_reset_at"], 1000 + 3 * 86400 + 22 * 3600 + 7 * 60)
        self.assertTrue(u["gemini"]["five_hour_disabled"])
        self.assertEqual(u["3p"]["five_hour_remaining_pct"], 100.0)
        self.assertFalse(u["3p"]["five_hour_disabled"])

    def test_usage_used_wording(self):
        txt = "GEMINI MODELS\n 5h: 30% used\n Weekly: 10% used\nCLAUDE AND GPT MODELS\n Weekly 55.5%\n"
        u = ar.parse_usage_text(txt, 0)
        self.assertEqual(u["gemini"]["five_hour_remaining_pct"], 70.0)
        self.assertEqual(u["gemini"]["weekly_remaining_pct"], 90.0)
        self.assertEqual(u["3p"]["weekly_remaining_pct"], 55.5)

    def test_parse_duration(self):
        self.assertEqual(ar.parse_duration("3d 22h 7m"), 3 * 86400 + 22 * 3600 + 420)
        self.assertEqual(ar.parse_duration("in 5 hours"), 18000)
        self.assertIsNone(ar.parse_duration("Quota available"))

    def test_invocation_parsing(self):
        cfg = ar.DEFAULT_CONFIG
        inv = ar.parse_invocation(["--add-dir", "/x", "-p", "hello", "--output-format", "json"], cfg)
        self.assertTrue(inv.headless)
        self.assertEqual(inv.args[inv.prompt_index], "hello")
        inv = ar.parse_invocation(["-p", "--effort", "high", "do it"], cfg)
        self.assertEqual(inv.args[inv.prompt_index], "do it")
        self.assertTrue(inv.user_effort)
        inv = ar.parse_invocation(["--print=hi there"], cfg)
        self.assertEqual(ar._get_prompt(inv, inv.prompt_index), "hi there")
        self.assertIsNone(ar.parse_invocation(["-c"], cfg).bypass_reason)
        self.assertIsNotNone(ar.parse_invocation(["-m", "x"], cfg).bypass_reason)


class TaskAndDistributionTests(Env):
    def _load_example_overrides(self) -> dict:
        with open(os.path.join(ROOT, "examples", "config.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        data["real_agy_path"] = self.real
        return data

    def test_classify_task_categories(self):
        cases = [
            ("audit JWT and SPIFFE token verification", "security"),
            ("Traceback (most recent call last):\n  File \"a.py\", line 1\nRuntimeError: boom", "debug"),
            ("design a distributed system architecture for multi-region failover", "architecture"),
            ("please do a code review of this PR diff for edge cases", "review"),
            ("implement a rate limiter middleware with unit tests", "coding"),
            ("fix typo in README and write a commit message", "quick"),
            ("compare Redis vs Valkey and explain how clustering works", "research"),
            ("hello there", "general"),
        ]
        for text, expected in cases:
            task, _signals = ar.classify_task(text)
            self.assertEqual(task, expected, f"prompt={text!r}")

    def test_short_engineering_prompts_score_medium_not_low(self):
        for prompt in (
            "implement rate limiter middleware",
            "write unit tests for parser",
            "add pagination endpoint to api",
            "review this PR diff for edge cases",
        ):
            score, _ = ar.score_prompt(prompt)
            self.assertEqual(ar.score_to_tier(score), "medium", f"prompt={prompt!r} score={score}")

    def test_multi_file_and_multi_step_signals(self):
        p = "Update src/auth.py and src/router.py:\n1. Validate input\n2. Add retry"
        score, reasons = ar.score_prompt(p)
        self.assertTrue(any("multi-file" in r for r in reasons), reasons)
        self.assertTrue(any("multi-step" in r for r in reasons), reasons)
        self.assertGreaterEqual(score, 2)

    def test_inline_task_and_combined_tags(self):
        self.assertEqual(ar.strip_inline_tags("!coding build parser"), ("build parser", None, "coding"))
        self.assertEqual(ar.strip_inline_tags("!high:security audit auth"), ("audit auth", "high", "security"))
        self.assertEqual(ar.strip_inline_tags("!arch:high design mesh"), ("design mesh", "high", "architecture"))
        self.assertEqual(ar.strip_inline_tags("!low !quick fix typo"), ("fix typo", "low", "quick"))
        self.assertEqual(ar.strip_inline_tags("not a !coding tag"), ("not a !coding tag", None, None))

    def test_task_cli_flag_stripped_and_validated(self):
        self.write_config(self._load_example_overrides())
        self.write_quota(bucket(80), bucket(80))
        r = self.run_agy("--tier", "medium", "--task", "coding", "-p", "hello")
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = self.last_argv()
        self.assertNotIn("--task", argv)
        self.assertEqual(self.model_effort(argv), ("claude-sonnet-5-5-medium", None))
        self.assertEqual(self.run_agy("--task", "nonexistent", "-p", "hi").returncode, 2)

    def test_interactive_prompt_classified(self):
        self.write_quota(bucket(80), bucket(80))
        r = self.run_agy("-i", "fix typo in README")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Gemini 4 Hydrogen", "low"))
        r = self.run_agy("-i", "design threat model for KubeRay")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Orchestrator (Neon)", "high"))

    def test_task_affinity_distributes_across_slug_models(self):
        self.write_config(self._load_example_overrides())
        self.write_quota(bucket(80), bucket(80))

        # Coding (medium) -> claude-sonnet-5-5-medium (no --effort flag for slug config)
        r = self.run_agy("-p", "implement rate limiter middleware")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("claude-sonnet-5-5-medium", None))

        # Architecture (high) -> gemini-pro-orchestrator-neon
        r = self.run_agy("-p", "architect distributed system design for failover")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("gemini-pro-orchestrator-neon", None))

        # Security (high) -> claude-opus-5-5-high
        r = self.run_agy("-p", "audit SPIFFE JWT validation")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("claude-opus-5-5-high", None))

        # Quick (low) -> gemini-4-hydrogen-low
        r = self.run_agy("-p", "fix typo in README")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("gemini-4-hydrogen-low", None))

    def test_weighted_distribution_uses_multiple_models_in_same_bucket(self):
        # Two models in the same 3p bucket with weights; Gemini depleted -> both 3p models get used!
        self.write_config({
            "tiers": {
                "medium": [
                    {"model": "gemini-pro-orchestrator", "bucket": "gemini", "weight": 0.4},
                    {"model": "gpt-oss-120b-medium", "bucket": "3p", "weight": 0.6},
                    {"model": "claude-sonnet-5-5-medium", "bucket": "3p", "weight": 0.4},
                ],
            },
        })
        self.write_quota(bucket(0.0), bucket(90.0))
        picked = []
        for _ in range(10):
            r = self.run_agy("--tier", "medium", "-p", "hello world")
            self.assertEqual(r.returncode, 0, r.stderr)
            picked.append(self.model_effort(self.last_argv())[0])
        self.assertIn("gpt-oss-120b-medium", picked)
        self.assertIn("claude-sonnet-5-5-medium", picked)
        self.assertGreaterEqual(picked.count("gpt-oss-120b-medium"), 5)
        self.assertGreaterEqual(picked.count("claude-sonnet-5-5-medium"), 3)

    def test_quota_paced_rebalancing_with_reset_windows(self):
        now = int(time.time())
        # Gemini: 40% left with 6 days remaining (pace ~0.47x, fast burn)
        # 3p:     60% left with 1 day remaining  (pace ~4.20x, large surplus about to expire)
        self.write_quota(
            bucket(40.0, weekly_reset_at=now + 6 * 86400),
            bucket(60.0, weekly_reset_at=now + 1 * 86400),
        )
        r = self.run_agy("--tier", "medium", "-p", "hello")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "Claude Sonnet 5.5")
        self.assertIn("quota-paced", r.stderr)

    def test_low_quota_rebalancing_without_reset_timestamps(self):
        # Gemini at 20% (< 35% rebalance threshold), 3p at 90% -> shift load before 0%
        self.write_quota(bucket(20.0), bucket(90.0))
        r = self.run_agy("--tier", "medium", "-p", "hello")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "Claude Sonnet 5.5")

    def test_reserve_for_high_tier_and_candidate_floor(self):
        # Gemini at 10% (< reserve_for_high_pct=15%), 3p at 80%
        # medium should avoid Gemini (preserve for high), while high can still use Gemini if preferred
        self.write_quota(bucket(10.0), bucket(80.0))
        r = self.run_agy("--tier", "medium", "-p", "hello")
        self.assertEqual(self.model_effort(self.last_argv())[0], "Claude Sonnet 5.5")
        self.assertIn("quota-reserve", r.stderr)

        # Per-candidate min_bucket_pct: claude-opus-5-5-high requires >=20% 3p; at 3p=15% & gemini=0%,
        # high tier falls back to claude-sonnet-5-5-high instead of burning Opus!
        self.write_config(self._load_example_overrides())
        self.write_quota(bucket(0.0), bucket(15.0))
        r = self.run_agy("-p", "audit SPIFFE JWT validation")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "claude-sonnet-5-5-high")

    def test_priority_strategy_preserves_strict_order(self):
        overrides = self._load_example_overrides()
        overrides["routing"]["strategy"] = "priority"
        self.write_config(overrides)
        self.write_quota(bucket(20.0), bucket(100.0))
        r = self.run_agy("-p", "implement rate limiter middleware")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "gemini-pro-orchestrator")


class CooldownAndTelemetryTests(Env):
    def test_per_model_cooldown_fails_over_within_same_bucket(self):
        # Gemini is depleted; high tier has Claude Opus 5.5 and Claude Sonnet 5.5 both in 3p.
        # When Opus hits 429, agy-route cools down ONLY Opus, keeps 3p alive, and retries on Sonnet!
        self.write_quota(bucket(0.0), bucket(100.0))
        r = self.run_agy("-p", "audit SPIFFE JWT validation",
                         env={"FAKE_AGY_429_MODELS": "Claude Opus 5.5"})
        self.assertEqual(r.returncode, 0, r.stderr)
        models = [self.model_effort(c["argv"])[0] for c in self.calls()]
        self.assertEqual(models, ["Claude Opus 5.5", "Claude Sonnet 5.5"])
        q = self.read_quota()
        self.assertEqual(q["buckets"]["3p"]["weekly_remaining_pct"], 100.0)
        self.assertIn("Claude Opus 5.5", q.get("model_cooldowns", {}))

        # Next high request automatically skips cooled-down Opus and routes directly to Sonnet.
        r2 = self.run_agy("-p", "audit SPIFFE JWT validation")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "Claude Sonnet 5.5")

    def test_model_cooldown_preserved_across_statusline_update(self):
        now = time.time()
        state = ar.merge_buckets(
            None,
            {"3p": bucket(90.0)},
            "429",
            now,
            model_cooldowns={
                "Claude Opus 5.5": {"until": int(now + 600), "bucket": "3p", "reason": "429"},
                "Expired Model": {"until": int(now - 10), "bucket": "3p", "reason": "429"},
            },
        )
        merged = ar.merge_buckets(state, {"gemini": bucket(50.0)}, "statusline", now + 5)
        self.assertIn("Claude Opus 5.5", merged.get("model_cooldowns", {}))
        self.assertNotIn("Expired Model", merged.get("model_cooldowns", {}))

    def test_cooldown_scope_model_never_poisons_bucket(self):
        self.write_config({"routing": {"cooldown_scope": "model"}})
        self.write_quota(bucket(80.0), bucket(100.0))
        r = self.run_agy("-p", "refactor module",
                         env={"FAKE_AGY_429_MODELS": "Orchestrator (Carbon)"})
        self.assertEqual(r.returncode, 0, r.stderr)
        q = self.read_quota()
        self.assertEqual(q["buckets"]["gemini"]["weekly_remaining_pct"], 80.0)
        self.assertIn("Orchestrator (Carbon)", q.get("model_cooldowns", {}))

    def test_two_hop_failover_with_max_failover_retries(self):
        self.write_config({"routing": {"max_failover_retries": 2}})
        self.write_quota(bucket(80.0), bucket(100.0))
        r = self.run_agy("-p", "design threat model for KubeRay",
                         env={"FAKE_AGY_429_MODELS": "Orchestrator (Neon)|Claude Opus 5.5"})
        self.assertEqual(r.returncode, 0, r.stderr)
        models = [self.model_effort(c["argv"])[0] for c in self.calls()]
        self.assertEqual(models, ["Orchestrator (Neon)", "Claude Opus 5.5", "Claude Sonnet 5.5"])

    def test_history_and_route_stats_and_status(self):
        with open(os.path.join(ROOT, "examples", "config.json"), encoding="utf-8") as fh:
            overrides = json.load(fh)
        overrides["real_agy_path"] = self.real
        self.write_config(overrides)
        now = int(time.time())
        self.write_quota(
            bucket(70.0, weekly_reset_at=now + 4 * 86400),
            bucket(85.0, weekly_reset_at=now + 3 * 86400),
        )
        self.run_agy("-p", "implement rate limiter middleware")
        self.run_agy("-p", "fix typo in README")
        self.run_agy("-p", "audit SPIFFE JWT validation")

        r_json = self.run_agy("--route-stats", "--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        stats = json.loads(r_json.stdout)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["by_task"]["coding"], 1)
        self.assertEqual(stats["by_task"]["quick"], 1)
        self.assertEqual(stats["by_task"]["security"], 1)
        self.assertIn("gemini", stats["by_bucket"])
        self.assertIn("3p", stats["by_bucket"])

        r_txt = self.run_agy("--route-stats")
        self.assertEqual(r_txt.returncode, 0, r_txt.stderr)
        self.assertIn("By pool:", r_txt.stdout)
        self.assertIn("By model:", r_txt.stdout)
        self.assertIn("By task:", r_txt.stdout)

        r_status = self.run_agy("--route-status")
        self.assertEqual(r_status.returncode, 0, r_status.stderr)
        self.assertIn("pace=", r_status.stdout)
        self.assertIn("Task routing preview", r_status.stdout)
        self.assertIn("Recent usage", r_status.stdout)

    def test_route_classify_and_dry_run_no_history(self):
        self.write_quota(bucket(80.0), bucket(80.0))
        r = self.run_agy("--route-classify", "implement rate limiter middleware")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["tier"], "medium")
        self.assertEqual(data["task"], "coding")
        self.assertIsNotNone(data["selected"])

        r_dry = self.run_agy("-p", "implement rate limiter middleware", env={"AGY_ROUTE_DRY_RUN": "1"})
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.cache, "history.jsonl")))


SAMPLE_MODELS_TEXT = (
    "\r\u280b Fetching available models...\r\x1b[0mgemini-4-neon-high             Gemini 4 Neon (High)\n"
    "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n"
    "gemini-4-carbon-medium         Gemini 4 Carbon (Medium)\n"
    "gemini-4-hydrogen-low          Gemini 4 Hydrogen (Low)\n"
    "gemini-pro-orchestrator-neon   Orchestrator (Neon)\n"
    "gemini-pro-orchestrator        Orchestrator (Carbon)\n"
    "gemini-pro-orchestrator-argon  Orchestrator (Argon)\n"
    "claude-opus-5-5-medium         Claude Opus 5.5 (Medium)\n"
    "claude-opus-5-5-high           Claude Opus 5.5 (High)\n"
    "claude-sonnet-5-5-low          Claude Sonnet 5.5 (Low)\n"
    "claude-sonnet-5-5-medium       Claude Sonnet 5.5 (Medium)\n"
    "claude-sonnet-5-5-high         Claude Sonnet 5.5 (High)\n"
)


class RebalanceTests(Env):
    def test_parse_models_text_handles_spinner_ansi_and_json(self):
        parsed = ar.parse_models_text(SAMPLE_MODELS_TEXT)
        slugs = [m["model"] for m in parsed]
        self.assertIn("gemini-4-neon-high", slugs)
        self.assertIn("gemini-pro-orchestrator-argon", slugs)
        self.assertIn("claude-opus-5-5-high", slugs)
        self.assertEqual(len(slugs), 12)
        argon = next(m for m in parsed if m["model"] == "gemini-pro-orchestrator-argon")
        self.assertEqual(argon["bucket"], "gemini")
        self.assertEqual(argon["family"], "orchestrator-argon")

        j_parsed = ar.parse_models_text(json.dumps([
            {"id": "gemini-4-hydrogen-low", "display_name": "Gemini 4 Hydrogen (Low)"},
            "claude-sonnet-5-5-medium",
        ]))
        self.assertEqual([m["model"] for m in j_parsed],
                         ["gemini-4-hydrogen-low", "claude-sonnet-5-5-medium"])

    def test_rebalance_prunes_stale_adds_live_and_writes_config(self):
        with open(os.path.join(ROOT, "examples", "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["real_agy_path"] = self.real
        self.write_config(cfg)

        usage = (
            "GEMINI MODELS\n"
            "  5-hour limit      Disabled\n"
            "  Weekly limit      90.00% remaining    Resets in 5d 0h 0m\n"
            "CLAUDE AND GPT MODELS\n"
            "  5-hour limit      100.00% remaining\n"
            "  Weekly limit      100.00% remaining   Quota available\n"
        )
        r = self.run_agy("--route-rebalance", "--json",
                         env={"FAKE_AGY_MODELS": SAMPLE_MODELS_TEXT, "FAKE_AGY_USAGE": usage})
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertEqual(report["discovered_count"], 12)
        pruned_models = [p["model"] for p in report["pruned"]]
        self.assertIn("gpt-oss-120b-medium", pruned_models)

        # Config file on disk was updated atomically and preserves classifier/real_agy_path.
        with open(self.cfg_path, encoding="utf-8") as fh:
            updated = json.load(fh)
        self.assertEqual(updated["real_agy_path"], self.real)
        med_models = [c["model"] for c in updated["tiers"]["medium"]]
        self.assertNotIn("gpt-oss-120b-medium", med_models)
        self.assertIn("gemini-pro-orchestrator", med_models)
        self.assertIn("claude-sonnet-5-5-medium", med_models)
        self.assertIn("gemini-4-carbon-medium", med_models)
        high_models = [c["model"] for c in updated["tiers"]["high"]]
        self.assertIn("gemini-4-neon-high", high_models)
        for tier in ar.TIERS:
            w_sum = sum(c["weight"] for c in updated["tiers"][tier])
            self.assertAlmostEqual(w_sum, 1.0, places=2)

    def test_rebalance_shifts_weights_and_prefs_when_pool_depleted(self):
        self.write_config({"tiers": ar.DEFAULT_CONFIG["tiers"]})
        r = self.run_agy("--route-rebalance", "--json",
                         env={"FAKE_AGY_MODELS": SAMPLE_MODELS_TEXT, "FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        # USAGE_TEXT has Gemini 0% and 3p 100% -> 3p dominates weights & all task prefs
        self.assertGreaterEqual(report["pool_shares"]["3p"], 0.9)
        self.assertLessEqual(report["pool_shares"]["gemini"], 0.1)
        for task, pref in report["task_preferences"].items():
            self.assertEqual(pref["buckets"][0], "3p", f"task={task}")
        self.assertEqual(report["tiers"]["high"][0]["bucket"], "3p")

    def test_rebalance_dry_run_and_no_prune_and_missing_models_fallback(self):
        with open(os.path.join(ROOT, "examples", "config.json"), encoding="utf-8") as fh:
            orig = json.load(fh)
        orig["real_agy_path"] = self.real
        self.write_config(orig)
        with open(self.cfg_path, encoding="utf-8") as fh:
            before_text = fh.read()

        # --dry-run must NOT modify config.json
        r_dry = self.run_agy("--route-rebalance", "--dry-run",
                             env={"FAKE_AGY_MODELS": SAMPLE_MODELS_TEXT, "FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertIn("DRY RUN", r_dry.stdout)
        with open(self.cfg_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before_text)

        # --no-prune keeps gpt-oss-120b-medium even when absent from agy models
        r_np = self.run_agy("--route-rebalance", "--no-prune", "--json",
                            env={"FAKE_AGY_MODELS": SAMPLE_MODELS_TEXT, "FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertEqual(r_np.returncode, 0, r_np.stderr)
        med_models = [c["model"] for c in json.loads(r_np.stdout)["tiers"]["medium"]]
        self.assertIn("gpt-oss-120b-medium", med_models)

        # Empty `agy models` output still rebalances weights without dropping models
        r_empty = self.run_agy("--route-rebalance", "--json",
                               env={"FAKE_AGY_MODELS": "", "FAKE_AGY_USAGE": USAGE_TEXT})
        self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
        rep = json.loads(r_empty.stdout)
        self.assertEqual(rep["discovered_count"], 0)
        self.assertEqual(rep["pruned"], [])
        self.assertGreater(len(rep["tiers"]["medium"]), 0)

    def test_help_shows_wrapper_options(self):
        # agy --help runs real agy --help and appends agy-route options
        r = self.run_agy("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.last_argv(), ["--help"])
        self.assertIn("agy-route wrapper options", r.stdout)
        self.assertIn("--route-rebalance", r.stdout)

        # --route-help prints full wrapper help without invoking real agy
        calls_before = len(self.calls())
        r_rh = self.run_agy("--route-help")
        self.assertEqual(r_rh.returncode, 0, r_rh.stderr)
        self.assertEqual(len(self.calls()), calls_before)
        self.assertIn("Environment variables:", r_rh.stdout)
        self.assertIn("--route-rebalance", r_rh.stdout)

        # Invoking via `agy-route --help` prints full wrapper help directly
        r_ar = self.run_agy("--help", exe=LAUNCHER)
        self.assertEqual(r_ar.returncode, 0, r_ar.stderr)
        self.assertEqual(len(self.calls()), calls_before)
        self.assertIn("Environment variables:", r_ar.stdout)


class StickyResumeTests(Env):
    def test_continue_and_resume_preserve_model_without_model_flag(self):
        self.write_quota(bucket(80.0), bucket(90.0))
        r1 = self.run_agy("-c")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.last_argv(), ["-c"])
        self.assertIn("cache-sticky", r1.stderr)

        r2 = self.run_agy("-r", "conv-42", "-p", "add one more test")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self.last_argv(), ["-r", "conv-42", "-p", "add one more test"])
        self.assertNotIn("--model", self.last_argv())

    def test_explicit_tier_or_inline_tag_overrides_sticky_resume(self):
        self.write_quota(bucket(80.0), bucket(90.0))
        r1 = self.run_agy("-c", "--tier", "high")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Orchestrator (Neon)", "high"))

        r2 = self.run_agy("-r", "conv-42", "-p", "!low fix typo")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Gemini 4 Hydrogen", "low"))

    def test_resume_switches_proactively_when_previous_pool_depleted(self):
        with open(os.path.join(ROOT, "examples", "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["real_agy_path"] = self.real
        self.write_config(cfg)

        # Start a session on conv-99 using coding -> claude-sonnet-5-5-medium (3p)
        self.write_quota(bucket(80.0), bucket(80.0))
        r1 = self.run_agy("--conversation", "conv-99", "--task", "coding", "-p", "implement parser")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "claude-sonnet-5-5-medium")

        # While 3p is still healthy, resuming conv-99 stays cache-sticky (no --model)
        r2 = self.run_agy("--conversation", "conv-99", "-p", "now refactor it")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertNotIn("--model", self.last_argv())
        self.assertIn("keeping claude-sonnet-5-5-medium", r2.stderr)

        # Now 3p depletes -> resuming conv-99 proactively switches to Gemini!
        self.write_quota(bucket(80.0), bucket(0.0))
        r3 = self.run_agy("--conversation", "conv-99", "-p", "continue coding")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("unavailable; re-routing", r3.stderr)
        self.assertIn("/compact", r3.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "gemini-pro-orchestrator")

    def test_sticky_resume_can_be_disabled_and_fast_fails_when_all_exhausted(self):
        now = int(time.time())
        self.write_quota(bucket(0.0, weekly_reset_at=now + 3600),
                         bucket(0.0, weekly_reset_at=now + 7200))
        r_ex = self.run_agy("-c")
        self.assertEqual(r_ex.returncode, 1)
        self.assertIn("all quota pools exhausted", r_ex.stderr)

        self.write_config({"routing": {"sticky_resume": False}})
        self.write_quota(bucket(80.0), bucket(80.0))
        r_off = self.run_agy("-c")
        self.assertEqual(r_off.returncode, 0, r_off.stderr)
        self.assertIn("--model", self.last_argv())

    def test_idle_resume_warning_fires_after_threshold(self):
        self.write_quota(bucket(80.0), bucket(80.0))
        os.makedirs(self.cache, exist_ok=True)
        # Seed a 3-hour-old history entry for conv-old and a 5-min-old entry for conv-fresh.
        now = int(time.time())
        with open(os.path.join(self.cache, "history.jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": now - 3 * 3600, "tier": "medium", "task": "coding",
                "model": "Orchestrator (Carbon)", "bucket": "gemini",
                "headless": True, "retry": False, "conv_id": "conv-old",
            }) + "\n")
            fh.write(json.dumps({
                "ts": now - 300, "tier": "medium", "task": "coding",
                "model": "Orchestrator (Carbon)", "bucket": "gemini",
                "headless": True, "retry": False, "conv_id": "conv-fresh",
            }) + "\n")

        r_old = self.run_agy("-r", "conv-old", "-p", "continue")
        self.assertEqual(r_old.returncode, 0, r_old.stderr)
        self.assertIn("session idle", r_old.stderr)
        self.assertIn("prompt cache likely cold", r_old.stderr)

        r_fresh = self.run_agy("-r", "conv-fresh", "-p", "continue")
        self.assertEqual(r_fresh.returncode, 0, r_fresh.stderr)
        self.assertNotIn("session idle", r_fresh.stderr)

        # Setting idle_resume_warn_minutes=0 disables the hint.
        self.write_config({"routing": {"idle_resume_warn_minutes": 0}})
        r_quiet = self.run_agy("-r", "conv-old", "-p", "continue")
        self.assertNotIn("session idle", r_quiet.stderr)

    def test_pre_switch_compact_runs_on_old_model_when_explicit_switch(self):
        self.write_config({"routing": {"auto_compact_on_switch": True}})
        self.write_quota(bucket(80.0), bucket(80.0))
        # First start conv-1 on medium (Orchestrator (Carbon)).
        r1 = self.run_agy("-r", "conv-1", "--tier", "medium", "-p", "start")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(len(self.calls()), 1)

        # Now explicitly switch conv-1 to high (Orchestrator (Neon)) -> pre-compacts on Carbon first!
        r2 = self.run_agy("-r", "conv-1", "--tier", "high", "-p", "deep audit")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1]["argv"], [
            "--model", "Orchestrator (Carbon)", "--conversation", "conv-1", "-p", "/compact",
        ])
        self.assertEqual(self.model_effort(calls[2]["argv"]), ("Orchestrator (Neon)", "high"))
        self.assertIn("running pre-switch /compact on Orchestrator (Carbon)", r2.stderr)

    def test_pre_switch_compact_uses_new_model_when_old_pool_depleted(self):
        with open(os.path.join(ROOT, "examples", "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["real_agy_path"] = self.real
        cfg["routing"]["auto_compact_on_switch"] = True
        self.write_config(cfg)

        self.write_quota(bucket(80.0), bucket(80.0))
        r1 = self.run_agy("--conversation", "conv-2", "--task", "coding", "-p", "implement parser")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.model_effort(self.last_argv())[0], "claude-sonnet-5-5-medium")

        # 3p depletes -> switches to gemini-pro-orchestrator and runs /compact on the new model.
        self.write_quota(bucket(80.0), bucket(0.0))
        r2 = self.run_agy("--conversation", "conv-2", "-p", "continue coding")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        calls = self.calls()
        self.assertEqual(calls[-2]["argv"], [
            "--model", "gemini-pro-orchestrator", "--conversation", "conv-2", "-p", "/compact",
        ])
        self.assertEqual(self.model_effort(calls[-1]["argv"])[0], "gemini-pro-orchestrator")

    def test_pre_switch_compact_skips_same_model_and_fails_open(self):
        self.write_config({"routing": {"auto_compact_on_switch": True}})
        self.write_quota(bucket(80.0), bucket(80.0))
        self.run_agy("-r", "conv-3", "--tier", "medium", "-p", "start")

        # Same model selected (still medium -> Orchestrator (Carbon)) -> NO compact call.
        self.run_agy("-r", "conv-3", "--tier", "medium", "-p", "more")
        self.assertEqual(len(self.calls()), 2)

        # If pre-switch /compact fails (e.g. old model returns error), switch still proceeds!
        r = self.run_agy("-r", "conv-3", "--tier", "high", "-p", "escalate",
                         env={"FAKE_AGY_429_MODELS": "Orchestrator (Carbon)"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pre-switch /compact failed", r.stderr)
        self.assertEqual(self.model_effort(self.last_argv()), ("Orchestrator (Neon)", "high"))


if __name__ == "__main__":
    unittest.main()
