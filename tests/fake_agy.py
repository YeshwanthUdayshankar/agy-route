#!/usr/bin/env python3
"""Stand-in for the real `agy` binary used by the agy-route test suite.

Behaviour is driven by environment variables:
  FAKE_AGY_LOG          append one JSON line per invocation: {"argv": [...], "stdin": "..."}
  FAKE_AGY_429_MODELS   '|'-separated model names that fail with a 429 on stderr
  FAKE_AGY_USAGE        text printed for `-p /usage`
  FAKE_AGY_MODELS       text printed for `models`
  FAKE_AGY_SLEEP        seconds to sleep on `-p /usage` (to test the probe timeout)
"""
import json
import os
import select
import sys
import time

argv = sys.argv[1:]
stdin = ""
if not sys.stdin.isatty():
    r, _, _ = select.select([sys.stdin], [], [], 0.2)
    if r:
        stdin = sys.stdin.read()

if os.environ.get("FAKE_AGY_LOG"):
    with open(os.environ["FAKE_AGY_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")

if argv[:1] == ["models"]:
    sys.stdout.write(os.environ.get("FAKE_AGY_MODELS", ""))
    sys.exit(0)

if argv[:2] == ["-p", "/usage"]:
    time.sleep(float(os.environ.get("FAKE_AGY_SLEEP", "0")))
    sys.stdout.write(os.environ.get("FAKE_AGY_USAGE", ""))
    sys.exit(0)

model = argv[argv.index("--model") + 1] if "--model" in argv else ""
failing = [m for m in os.environ.get("FAKE_AGY_429_MODELS", "").split("|") if m]
if model in failing:
    sys.stderr.write("Error: 429 RESOURCE_EXHAUSTED: quota exceeded for model\n")
    sys.exit(1)

sys.stdout.write(f"fake-agy response model={model}\n")
sys.exit(0)
