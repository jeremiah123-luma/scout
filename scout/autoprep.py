"""Build prep kits with nobody at the keyboard.

    .venv/bin/python -m scout.autoprep run              # pick postings and build their kits (does nothing while off)
    .venv/bin/python -m scout.autoprep run --dry-run    # print what a run would pick; starts nothing
    .venv/bin/python -m scout.autoprep run --key <key>  # one posting, picked by hand (works while off)
    .venv/bin/python -m scout.autoprep on | off         # the switch (config/autoprep.yaml `enabled`, or data/autoprep.off)
    .venv/bin/python -m scout.autoprep status           # the switch, today's count, the last outcomes
    .venv/bin/python -m scout.autoprep schedule         # have macOS start a run at the hours in the config
    .venv/bin/python -m scout.autoprep unschedule

Each kit is one headless Claude Code run of the /autoprep command (.claude/commands/autoprep.md), started
here with a short list of allowed tools. It runs on the Mac, because me/ (the profile, the voice rules, the
resumes) never leaves it. This file only picks, starts, checks, and reports; it writes no application text
and it never submits anything.

The model is whatever Claude Code is signed in to. To try another one, put KEY=value lines in
me/autoprep.env (gitignored), for example ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN, ANTHROPIC_MODEL,
ANTHROPIC_DEFAULT_HAIKU_MODEL, CLAUDE_CODE_SUBAGENT_MODEL; they are passed to the run and nowhere else.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

from scout import alerts, notify, tracker

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CONFIG_PATH = ROOT / "config" / "autoprep.yaml"
STATE_PATH = DATA / "autoprep.json"      # every attempt, so nothing is tried twice in a row
OUTCOMES = DATA / "autoprep"             # one file per key, written by the /autoprep run itself
OFF_FILE = DATA / "autoprep.off"
LOCK = DATA / "autoprep.lock"
LOGS = DATA / "autoprep" / "logs"
MODEL_ENV = ROOT / "me" / "autoprep.env"

LABEL = "com.scout.autoprep"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"

DONE = ("prepped", "ineligible", "closed")   # never tried again
KEY_OK = re.compile(r"^[a-z0-9][a-z0-9._-]{0,200}$")   # a key goes on a command line; keep it boring


def _json(path: Path, fallback):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


def load_config(path: Path = CONFIG_PATH) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def is_on(config: dict, off_file: Path = OFF_FILE) -> bool:
    return bool(config.get("enabled")) and not off_file.exists()


# ---------------------------------------------------------------- picking (pure; tested)

def _day(stamp: str) -> str:
    return (stamp or "")[:10]


def pick(matches: list[dict], tracked: dict, passed: dict, queue: list[dict], state: dict,
         config: dict, weights: dict, today: str) -> list[dict]:
    """The postings this run should build, best first. Recently queued ones lead; then Scout's own picks.

    Left out: anything with a tracker state or a Pass, anything its own page rules out, anything already
    built or ruled out by an earlier run, a failure newer than retry_after_days, and a company past its
    weekly cap. The day's cap counts every attempt, good or bad, since each one costs a run.
    """
    attempts = state.get("attempts", {})
    since = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
    retry_from = (date.fromisoformat(today) - timedelta(days=int(config.get("retry_after_days", 7)))).isoformat()
    left_today = int(config.get("max_per_day", 4)) - sum(1 for a in attempts.values() if _day(a.get("at")) == today)
    room = min(int(config.get("max_per_run", 2)), left_today)
    if room <= 0:
        return []

    per_company: dict[str, int] = {}
    for a in attempts.values():
        if a.get("outcome") == "prepped" and _day(a.get("at")) >= since:
            per_company[a.get("company_key", "")] = per_company.get(a.get("company_key", ""), 0) + 1

    def open_to_try(m: dict) -> bool:
        key = m.get("key", "")
        if not KEY_OK.match(key) or key in tracked or key in passed:
            return False
        if m.get("eligibility") in alerts.RULED_OUT:
            return False
        last = attempts.get(key)
        if last and (last.get("outcome") in DONE or _day(last.get("at")) > retry_from):
            return False
        return True

    by_key = {m["key"]: m for m in matches if m.get("key")}
    # A "Prep this" tap goes stale: past queue_max_age_days it no longer jumps the line (the posting can
    # still be picked on its own score).
    tapped_from = (date.fromisoformat(today) - timedelta(days=int(config.get("queue_max_age_days", 7)))).isoformat()
    queued = [by_key[q["key"]] for q in sorted(queue, key=lambda q: q.get("at", ""), reverse=True)
              if q.get("key") in by_key and _day(q.get("at")) >= tapped_from]
    own = []
    if config.get("pick_own", True):
        floor = int(config.get("min_score", 60))
        own = sorted((m for m in matches if alerts.is_instant(m, weights) and m.get("score", 0) >= floor),
                     key=lambda m: m.get("score", 0), reverse=True)

    cap = int(config.get("max_per_company", 2))
    chosen, taken = [], set()
    for m in queued + own:
        company = m.get("company_key") or m.get("company", "")
        if m["key"] in taken or not open_to_try(m) or per_company.get(company, 0) >= cap:
            continue
        chosen.append(m)
        taken.add(m["key"])
        per_company[company] = per_company.get(company, 0) + 1
        if len(chosen) >= room:
            break
    return chosen


def summary_push(results: list[dict], review_url: str | None) -> dict | None:
    """One push for the whole run. Company and title only, like every other Scout push."""
    if not results:
        return None
    ready = [r for r in results if r["outcome"] == "prepped"]
    out = [r for r in results if r["outcome"] in ("ineligible", "closed")]
    stuck = [r for r in results if r["outcome"] in ("unreadable", "failed")]
    lines = [f"Ready: {r['company']} | {r['title']}" + (f" ({r['open_questions']} to answer)" if r.get("open_questions") else "")
             for r in ready]
    lines += [f"Ruled out: {r['company']} | {r['title']}" for r in out]
    lines += [f"Needs you: {r['company']} | {r['title']} ({r['outcome']})" for r in stuck]
    if ready:
        title = f"Scout: {len(ready)} kit{'s' if len(ready) != 1 else ''} ready to review"
    elif stuck:
        title = "Scout: a kit needs you"
    else:
        title = "Scout: checked, nothing to build"
    return {"title": title, "message": "\n".join(lines), "click": review_url,
            "priority": 3 if ready or stuck else 2, "tags": ["memo"]}


# ---------------------------------------------------------------- running (touches the machine)

def _env_lines(path: Path) -> dict:
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def _run_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDECODE") and k != "CLAUDE_CODE_ENTRYPOINT"}
    env.update(_env_lines(MODEL_ENV))
    return env


def _py(*args: str) -> None:
    subprocess.run([sys.executable, "-m", *args], cwd=ROOT, check=False, timeout=180,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_one(m: dict, config: dict) -> dict:
    """Start one /autoprep run, wait, and read what it reported. Never trusts the report alone:
    "prepped" counts only when the tracker says Prepped."""
    key = m["key"]
    OUTCOMES.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    report = OUTCOMES / f"{key}.json"
    report.unlink(missing_ok=True)
    cmd = ["claude", "-p", f"/autoprep {key}", "--permission-mode", "acceptEdits",
           "--allowedTools", *config.get("allowed_tools", [])]
    outcome, note = "failed", ""
    try:
        with open(LOGS / f"{key}.log", "w", encoding="utf-8") as log:
            done = subprocess.run(cmd, cwd=ROOT, env=_run_env(), stdout=log, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, timeout=int(config.get("minutes_per_kit", 40)) * 60)
        if done.returncode != 0:
            note = f"claude exited {done.returncode}"
    except subprocess.TimeoutExpired:
        note = "ran past the time limit"
    except OSError as e:
        note = f"could not start claude: {e}"

    told = _json(report, {})
    if told.get("outcome") in ("prepped", "ineligible", "closed", "unreadable", "failed"):
        outcome, note = told["outcome"], str(told.get("note", ""))[:300] or note
    elif not note:
        note = "the run ended without a report"
    if outcome == "prepped" and tracker.load().get(key, {}).get("state") != "Prepped":
        outcome, note = "failed", "reported a kit, but the tracker does not say Prepped"
    if outcome in ("ineligible", "closed"):
        # Ruled out by the posting itself: record it like a Pass so it leaves the New page and is not retried.
        _py("scout.sync", "pull")
        t = tracker.load()
        tracker.set_state(t, key, "Passed", note=f"unattended prep: {outcome}. {note}", match=m)
        tracker.save(t)
        _py("scout.sync", "push", "--tracker-only")
    return {"key": key, "company": m.get("company", ""), "title": m.get("title", ""),
            "company_key": m.get("company_key") or m.get("company", ""), "outcome": outcome, "note": note,
            "open_questions": int(told.get("open_questions") or 0), "at": datetime.now().isoformat(timespec="seconds")}


def _locked() -> bool:
    """One run at a time. A lock left by a run that died is ignored."""
    try:
        os.kill(int(LOCK.read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def _topic() -> str | None:
    f = ROOT / "me" / "ntfy-topic.txt"
    return notify.topic_from_env() or (f.read_text(encoding="utf-8").strip() if f.exists() else None) or None


def run(args) -> int:
    config = load_config()
    if not args.key and not args.dry_run and not is_on(config):
        print("autoprep is off (python -m scout.autoprep on)")
        return 0
    if not args.dry_run and _locked():
        print("another autoprep run is still going")
        return 0
    if not args.dry_run:
        _py("scout.sync", "pull")   # the phone's queue, passes, and tracker; the cron's newest matches

    matches = _json(DATA / "matches.json", {}).get("matches", [])
    state = _json(STATE_PATH, {"attempts": {}})
    if args.key:
        chosen = [m for m in matches if m.get("key") == args.key]
        if not chosen:
            print(f"{args.key}: not in data/matches.json")
            return 1
    else:
        weights = yaml.safe_load((ROOT / "config" / "scoring.yaml").read_text(encoding="utf-8"))
        chosen = pick(matches, tracker.load(), _json(DATA / "passed.json", {}), _json(DATA / "queue.json", []),
                      state, config, weights, date.today().isoformat())
    for m in chosen:
        print(f"{'would build' if args.dry_run else 'building'}: [{m.get('score')}] {m.get('company')} | {m.get('title')}  ({m['key']})")
    if args.dry_run or not chosen:
        if not chosen:
            print("nothing to build")
        return 0

    LOCK.write_text(str(os.getpid()))
    results = []
    try:
        for m in chosen:
            if not args.key and not is_on(load_config()):   # the switch is checked again before every kit
                print("switched off; stopping")
                break
            r = build_one(m, config)
            results.append(r)
            state.setdefault("attempts", {})[r["key"]] = r
            STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False), encoding="utf-8")
            print(f"  {r['outcome']}: {r['note']}")
    finally:
        LOCK.unlink(missing_ok=True)

    push, topic = summary_push(results, None), _topic()
    if push and topic:
        url = _env_lines(ROOT / "me" / "dashboard.env").get("SCOUT_URL", "").rstrip("/")
        push["click"] = f"{url}/review" if url else None
        notify.Ntfy(topic).send(**push)
    return 0


def run_then_fill(args) -> int:
    """A scheduled run builds kits, then fills the forms of kits that are ready (config/autofill.yaml)."""
    code = run(args)
    if not args.key and not args.dry_run:
        from scout import autofill   # imported here: autofill imports this module
        autofill.run(argparse.Namespace(key="", dry_run=False))
    return code


def switch(on: bool) -> int:
    text = CONFIG_PATH.read_text(encoding="utf-8")
    CONFIG_PATH.write_text(re.sub(r"(?m)^enabled:.*$", f"enabled: {'true' if on else 'false'}", text, count=1), encoding="utf-8")
    if on:
        OFF_FILE.unlink(missing_ok=True)
    print(f"autoprep is {'on' if on else 'off'}")
    return 0


def schedule_plist(config: dict, root: Path, python: str) -> dict:
    """The launchd job: one `run` at each hour in the config. A time missed while the Mac slept runs once
    on wake. launchd starts jobs with a bare PATH, so Homebrew (claude, pdftoppm) is added here."""
    minute = int(config.get("run_minute", 30))
    return {
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "scout.autoprep", "run"],
        "WorkingDirectory": str(root),
        "StartCalendarInterval": [{"Hour": int(h), "Minute": minute} for h in config.get("run_hours", [])],
        "RunAtLoad": False,
        "ProcessType": "Background",
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
        "StandardOutPath": str(root / "data" / "autoprep" / "logs" / "launchd.log"),
        "StandardErrorPath": str(root / "data" / "autoprep" / "logs" / "launchd.log"),
    }


def schedule(on: bool) -> int:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], check=False, capture_output=True)
    if not on:
        PLIST.unlink(missing_ok=True)
        print("unscheduled")
        return 0
    config = load_config()
    if not config.get("run_hours"):
        print("config/autoprep.yaml has no run_hours")
        return 1
    LOGS.mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump(schedule_plist(config, ROOT, sys.executable), f)
    done = subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], capture_output=True, text=True)
    if done.returncode != 0:
        print(f"launchctl would not load it: {done.stderr.strip()}")
        return 1
    times = ", ".join(datetime(2000, 1, 1, int(h), int(config.get("run_minute", 30))).strftime("%-I:%M %p")
                      for h in config["run_hours"])
    print(f"scheduled: {times}" + ("" if is_on(config) else " (autoprep is off, so runs do nothing until `on`)"))
    return 0


def status() -> int:
    config, state = load_config(), _json(STATE_PATH, {"attempts": {}})
    attempts = sorted(state.get("attempts", {}).values(), key=lambda a: a.get("at", ""), reverse=True)
    today = date.today().isoformat()
    print(f"autoprep is {'on' if is_on(config) else 'off'}, {'scheduled' if PLIST.exists() else 'not scheduled'}; "
          f"{sum(1 for a in attempts if _day(a.get('at')) == today)} of {config.get('max_per_day')} kits used today")
    for a in attempts[:10]:
        when = datetime.fromisoformat(a["at"]).strftime("%b %-d, %-I:%M %p")
        print(f"  {when}  {a['outcome']:<10} {a['company']} | {a['title']}" + (f"  ({a['note']})" if a["outcome"] != "prepped" and a.get("note") else ""))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--key", default="")
    for name in ("on", "off", "status", "schedule", "unschedule"):
        sub.add_parser(name)
    args = ap.parse_args()
    if args.cmd == "run":
        return run_then_fill(args)
    if args.cmd == "status":
        return status()
    if args.cmd in ("schedule", "unschedule"):
        return schedule(args.cmd == "schedule")
    return switch(args.cmd == "on")


if __name__ == "__main__":
    sys.exit(main())
