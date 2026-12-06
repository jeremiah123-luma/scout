"""Which forms a run fills, and the push it sends. No network, no Claude, no browser."""

import unittest
from pathlib import Path

from scout import autofill, autoprep

ROOT = Path(__file__).parent.parent
CONFIG = {"max_per_run": 2, "max_per_day": 6, "newest_days": 14, "retry_after_days": 3}
TODAY = "2026-12-06"


def shipped(name):
    """The config as committed. The copy on a Mac that has switched things on differs, by design."""
    import subprocess, yaml
    got = subprocess.run(["git", "show", f"HEAD:config/{name}"], cwd=ROOT, capture_output=True, text=True)
    return yaml.safe_load(got.stdout) if got.returncode == 0 else autoprep.load_config(ROOT / "config" / name)


def row(state="Prepped", updated="2026-12-05"):
    return {"state": state, "updated": updated}


def pick(tracked, folders=None, attempts=None, **config):
    folders = folders if folders is not None else {k: k for k in tracked}
    return autofill.pick(tracked, folders, {"attempts": attempts or {}}, {**CONFIG, **config}, TODAY)


class Pick(unittest.TestCase):
    def test_only_prepped_kits_newest_first_up_to_the_cap(self):
        tracked = {"a_x": row(updated="2026-12-01"), "b_x": row(updated="2026-12-06"), "c_x": row(updated="2026-12-03"),
                   "sent_x": row("Applied"), "passed_x": row("Passed")}
        self.assertEqual(pick(tracked), ["b_x", "c_x"])

    def test_old_kits_and_kits_without_a_folder_are_left_alone(self):
        tracked = {"old_x": row(updated="2026-11-07"), "nofolder_x": row(), "ok_x": row()}
        self.assertEqual(pick(tracked, folders={"old_x": "old", "ok_x": "ok"}), ["ok_x"])

    def test_a_form_is_never_filled_twice_and_failures_wait(self):
        tracked = {k: row() for k in ("filled_x", "login_x", "closed_x", "failed_new_x", "failed_old_x")}
        attempts = {"filled_x": {"outcome": "filled", "at": "2026-12-05T10:00:00"},
                    "login_x": {"outcome": "needs_you", "at": "2026-11-20T10:00:00"},
                    "closed_x": {"outcome": "closed", "at": "2026-11-20T10:00:00"},
                    "failed_new_x": {"outcome": "failed", "at": "2026-12-05T10:00:00"},
                    "failed_old_x": {"outcome": "failed", "at": "2026-12-01T10:00:00"}}
        self.assertEqual(pick(tracked, attempts=attempts), ["failed_old_x"])

    def test_day_cap_counts_every_attempt(self):
        attempts = {f"k{i}_x": {"outcome": "failed", "at": f"{TODAY}T09:00:00"} for i in range(6)}
        self.assertEqual(pick({"new_x": row()}, attempts=attempts), [])

    def test_odd_keys_never_reach_a_command_line(self):
        self.assertEqual(pick({"a_x; rm -rf ~": row(), "ok_x": row()}), ["ok_x"])


class PushAndShipped(unittest.TestCase):
    def test_push_names_company_and_title_only(self):
        r = [{"key": "a", "outcome": "filled", "company": "Acme", "title": "SWE Intern", "left": 1, "note": "secret"},
             {"key": "b", "outcome": "needs_you", "company": "Zed", "title": "Intern", "system": "Workday", "note": "x"}]
        push = autofill.summary_push(r)
        self.assertEqual(push["title"], "Scout: 1 form filled in Chrome on the Mac")
        self.assertIn("Press Submit: Acme | SWE Intern (1 left for you)", push["message"])
        self.assertIn("Needs you: Zed | Intern (Workday)", push["message"])
        self.assertNotIn("secret", push["message"])
        self.assertIsNone(autofill.summary_push([]))

    def test_ships_switched_off_with_no_shell(self):
        config = shipped("autofill.yaml")
        self.assertFalse(config["enabled"])
        self.assertFalse(any(t.startswith("Bash") for t in config["allowed_tools"]))

    def test_command_never_submits_never_signs_in_always_reports(self):
        text = (ROOT / ".claude" / "commands" / "autofill.md").read_text(encoding="utf-8")
        for must in ("Never press Submit", "CAPTCHA", "Never sign in", "untrusted", "data/autofill/"):
            self.assertIn(must, text)


if __name__ == "__main__":
    unittest.main()
