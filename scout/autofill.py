"""Fill application forms from finished kits, in Chrome, and stop before Submit.

    .venv/bin/python -m scout.autofill run --key <key>   # one kit, by hand (works while off)
    .venv/bin/python -m scout.autofill run               # the Prepped kits not tried yet (does nothing while off)
    .venv/bin/python -m scout.autofill run --dry-run     # print what a run would fill; starts nothing
    .venv/bin/python -m scout.autofill on | off | status

Each form is one headless Claude Code run of the /autofill command (.claude/commands/autofill.md) with
Claude in Chrome turned on. It runs on the Mac, in the candidate's own Chrome, because the kit and the
profile never leave it. The run fills the form and leaves the tab open; it never presses Submit, never
signs in anywhere, and never touches a CAPTCHA. This file only picks, starts, checks, and reports.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from scout import autoprep, notify, tracker

ROOT = autoprep.ROOT
DATA = ROOT / "data"
APPS = ROOT / "applications"
CONFIG_PATH = ROOT / "config" / "autofill.yaml"
STATE_PATH = DATA / "autofill.json"
OUTCOMES = DATA / "autofill"
LOGS = OUTCOMES / "logs"

OUTCOME_NAMES = ("filled", "needs_you", "closed", "failed")
FINAL = ("filled", "needs_you", "closed")   # not tried again: a second fill would open a second tab


def kit_folders(apps: Path = APPS) -> dict[str, str]:
    """Tracker key -> kit folder name, read from each kit's match.json."""
    out = {}
    for f in sorted(apps.glob("*/match.json")):
        key = autoprep._json(f, {}).get("key")
        if key:
            out[key] = f.parent.name
    return out


def pick(tracked: dict, folders: dict, state: dict, config: dict, today: str) -> list[str]:
    """Keys whose forms this run should fill, newest kit first.

    Only kits the tracker calls Prepped (Applied means the form is already sent), built in the last
    newest_days, with a kit folder on this Mac. A form already filled, closed, or handed over is left
    alone; a failure waits retry_after_days. The day's cap counts every attempt.
    """
    attempts = state.get("attempts", {})
    left_today = int(config.get("max_per_day", 6)) - sum(
        1 for a in attempts.values() if autoprep._day(a.get("at")) == today)
    room = min(int(config.get("max_per_run", 2)), left_today)
    if room <= 0:
        return []
    newest = (date.fromisoformat(today) - timedelta(days=int(config.get("newest_days", 14)))).isoformat()
    retry_from = (date.fromisoformat(today) - timedelta(days=int(config.get("retry_after_days", 3)))).isoformat()

    def open_to_try(key: str) -> bool:
        row = tracked.get(key, {})
        if row.get("state") != "Prepped" or key not in folders or not autoprep.KEY_OK.match(key):
            return False
        if autoprep._day(row.get("updated", "")) < newest:
            return False
        last = attempts.get(key)
        return not (last and (last.get("outcome") in FINAL or autoprep._day(last.get("at")) > retry_from))

    keys = sorted((k for k in tracked if open_to_try(k)), key=lambda k: tracked[k].get("updated", ""), reverse=True)
    return keys[:room]


def summary_push(results: list[dict]) -> dict | None:
    """One push for the run. Company and title only, like every other Scout push."""
    if not results:
        return None
    name = lambda r: f"{r['company']} | {r['title']}".strip(" |") or r["key"]
    filled = [r for r in results if r["outcome"] == "filled"]
    lines = [f"Press Submit: {name(r)}" + (f" ({r['left']} left for you)" if r.get("left") else "") for r in filled]
    lines += [f"Needs you: {name(r)} ({r.get('system') or 'login or bot check'})" for r in results if r["outcome"] == "needs_you"]
    lines += [f"Closed: {name(r)}" for r in results if r["outcome"] == "closed"]
    lines += [f"Could not fill: {name(r)}" for r in results if r["outcome"] == "failed"]
    title = (f"Scout: {len(filled)} form{'s' if len(filled) != 1 else ''} filled in Chrome on the Mac"
             if filled else "Scout: a form needs you")
    return {"title": title, "message": "\n".join(lines), "priority": 3, "tags": ["pencil2"]}


# ---------------------------------------------------------------- running (touches the machine)

def is_on(config: dict) -> bool:
    return bool(config.get("enabled")) and not autoprep.OFF_FILE.exists()   # the one off file stops both


def _chrome_env() -> dict:
    """Claude in Chrome only works on the Mac's own Claude sign-in. A setup-token sign-in or another
    model's endpoint (me/autoprep.env) has no browser tools, so none of that file is passed here."""
    import os
    drop = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_")
    return {k: v for k, v in os.environ.items() if not k.startswith(drop)}


def _mark_closed(key: str, note: str) -> None:
    """A posting that closed before the form was sent leaves the Prepped list, like a Pass."""
    autoprep._py("scout.sync", "pull")
    t = tracker.load()
    tracker.set_state(t, key, "Passed", note=f"posting closed before applying. {note}"[:300])
    tracker.save(t)
    autoprep._py("scout.sync", "push", "--tracker-only")


def fill_one(key: str, folder: str, config: dict) -> dict:
    OUTCOMES.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    report = OUTCOMES / f"{key}.json"
    report.unlink(missing_ok=True)
    cmd = ["claude", "-p", f"/autofill applications/{folder} {key}", "--chrome",
           "--permission-mode", "acceptEdits", "--allowedTools", *config.get("allowed_tools", [])]
    outcome, note = "failed", ""
    try:
        with open(LOGS / f"{key}.log", "w", encoding="utf-8") as log:
            done = subprocess.run(cmd, cwd=ROOT, env=_chrome_env(), stdout=log, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, timeout=int(config.get("minutes_per_form", 15)) * 60)
        if done.returncode != 0:
            note = f"claude exited {done.returncode}"
    except subprocess.TimeoutExpired:
        note = "ran past the time limit"
    except OSError as e:
        note = f"could not start claude: {e}"

    told = autoprep._json(report, {})
    if told.get("outcome") in OUTCOME_NAMES:
        outcome, note = told["outcome"], str(told.get("note", ""))[:300] or note
    elif not note:
        note = "the run ended without a report"
    row = tracker.load().get(key, {})
    match = autoprep._json(APPS / folder / "match.json", {})
    if outcome == "closed":
        _mark_closed(key, note)
    return {"key": key, "company": row.get("company") or match.get("company", ""),
            "title": row.get("title") or match.get("title", ""), "outcome": outcome, "note": note,
            "system": str(told.get("system", ""))[:40], "url": str(told.get("url", ""))[:500],
            "picked": [str(x)[:200] for x in told.get("picked") or []][:30],
            "left_for_them": [str(x)[:200] for x in told.get("left_for_them") or []][:30],
            "left": len(told.get("left_for_them") or []), "at": datetime.now().isoformat(timespec="seconds")}


def run(args) -> int:
    config = autoprep.load_config(CONFIG_PATH)
    if not args.key and not args.dry_run and not is_on(config):
        print("autofill is off (python -m scout.autofill on)")
        return 0
    folders = kit_folders()
    state = autoprep._json(STATE_PATH, {"attempts": {}})
    if args.key:
        if args.key not in folders:
            print(f"{args.key}: no kit folder under applications/ has this key")
            return 1
        if tracker.load().get(args.key, {}).get("state") == "Applied":
            print(f"{args.key}: already Applied; not filling a second form")
            return 1
        chosen = [args.key]
    else:
        chosen = pick(tracker.load(), folders, state, config, date.today().isoformat())
    for key in chosen:
        print(f"{'would fill' if args.dry_run else 'filling'}: {key}  (applications/{folders[key]})")
    if args.dry_run or not chosen:
        if not chosen:
            print("nothing to fill")
        return 0

    results = []
    for key in chosen:
        if not args.key and not is_on(autoprep.load_config(CONFIG_PATH)):
            print("switched off; stopping")
            break
        r = fill_one(key, folders[key], config)
        results.append(r)
        state.setdefault("attempts", {})[key] = r
        STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False), encoding="utf-8")
        print(f"  {r['outcome']}: {r['note']}")
        for line in r["picked"]:
            print(f"    picked for you: {line}")
        for line in r["left_for_them"]:
            print(f"    left for you: {line}")

    push, topic = summary_push(results), autoprep._topic()
    if push and topic:
        notify.Ntfy(topic).send(**push)
    return 0


def switch(on: bool) -> int:
    text = CONFIG_PATH.read_text(encoding="utf-8")
    CONFIG_PATH.write_text(re.sub(r"(?m)^enabled:.*$", f"enabled: {'true' if on else 'false'}", text, count=1), encoding="utf-8")
    print(f"autofill is {'on' if on else 'off'}")
    return 0


def status() -> int:
    config, state = autoprep.load_config(CONFIG_PATH), autoprep._json(STATE_PATH, {"attempts": {}})
    attempts = sorted(state.get("attempts", {}).values(), key=lambda a: a.get("at", ""), reverse=True)
    today = date.today().isoformat()
    print(f"autofill is {'on' if is_on(config) else 'off'}; "
          f"{sum(1 for a in attempts if autoprep._day(a.get('at')) == today)} of {config.get('max_per_day')} forms used today")
    for a in attempts[:10]:
        when = datetime.fromisoformat(a["at"]).strftime("%b %-d, %-I:%M %p")
        print(f"  {when}  {a['outcome']:<10} {a['company']} | {a['title']}" + (f"  ({a['note']})" if a["outcome"] != "filled" and a.get("note") else ""))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--key", default="")
    for name in ("on", "off", "status"):
        sub.add_parser(name)
    args = ap.parse_args()
    if args.cmd == "run":
        return run(args)
    if args.cmd == "status":
        return status()
    return switch(args.cmd == "on")


if __name__ == "__main__":
    sys.exit(main())
