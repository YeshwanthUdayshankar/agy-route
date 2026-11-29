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


if __name__ == "__main__":
    unittest.main()
