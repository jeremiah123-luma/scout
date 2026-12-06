"""Which postings an unattended run picks, the switch, and the push it sends. No network, no Claude."""

import re
import tempfile
import unittest
from pathlib import Path

from scout import autoprep

ROOT = Path(__file__).parent.parent
WEIGHTS = {"instant_min_score": 60}
CONFIG = {"enabled": True, "pick_own": True, "min_score": 60, "max_per_run": 2, "max_per_day": 4,
          "max_per_company": 2, "retry_after_days": 7}
TODAY = "2026-12-06"


def m(key, score=70, tier=1, company=None, **extra):
    return {"key": key, "score": score, "tier": tier, "company": company or key.split("_")[0],
            "company_key": company or key.split("_")[0], "title": "SWE Intern", "eligibility": "unknown", **extra}


def pick(matches, tracked=None, passed=None, queue=None, attempts=None, **config):
    return [x["key"] for x in autoprep.pick(matches, tracked or {}, passed or {}, queue or [],
                                            {"attempts": attempts or {}}, {**CONFIG, **config}, WEIGHTS, TODAY)]


class Pick(unittest.TestCase):
    def test_best_score_first_and_the_run_cap(self):
        self.assertEqual(pick([m("a_x", 61), m("b_x", 90), m("c_x", 75)]), ["b_x", "c_x"])

    def test_queued_postings_lead_even_when_they_would_not_push(self):
        got = pick([m("a_x", 90), m("low_x", 35, tier=3)], queue=[{"key": "low_x", "at": "2026-12-05T10:00:00Z"}])
        self.assertEqual(got, ["low_x", "a_x"])

    def test_old_taps_stop_jumping_the_line(self):
        old = [{"key": "low_x", "at": "2026-11-21T01:32:00.000Z"}]
        new = [{"key": "low_x", "at": "2026-12-01T01:32:00.000Z"}]
        self.assertEqual(pick([m("low_x", 50, tier=3)], queue=old), [])
        self.assertEqual(pick([m("low_x", 50, tier=3)], queue=new), ["low_x"])
        self.assertEqual(pick([m("low_x", 50, tier=3)], queue=old, queue_max_age_days=30), ["low_x"])

    def test_tracked_passed_and_ruled_out_are_left_alone(self):
        ms = [m("a_x"), m("b_x"), m("c_x", eligibility="ineligible"), m("d_x", eligibility="closed"), m("e_x", 62)]
        self.assertEqual(pick(ms, tracked={"a_x": {"state": "Applied"}}, passed={"b_x": "2026-12-01"}), ["e_x"])

    def test_tier_3_needs_a_program_to_be_picked(self):
        self.assertEqual(pick([m("a_x", 80, tier=3), m("b_x", 80, tier=3, early_career="strong")]), ["b_x"])

    def test_company_cap_counts_this_run_and_the_last_week(self):
        ms = [m("n_1", 90, company="nvidia"), m("n_2", 89, company="nvidia"), m("n_3", 88, company="nvidia"), m("a_1", 61)]
        self.assertEqual(pick(ms, max_per_run=4), ["n_1", "n_2", "a_1"])
        earlier = {"n_0": {"outcome": "prepped", "at": "2026-12-02T09:00:00", "company_key": "nvidia"}}
        self.assertEqual(pick(ms, attempts=earlier, max_per_run=4), ["n_1", "a_1"])

    def test_day_cap_counts_every_attempt(self):
        used = {f"k_{i}": {"outcome": "failed", "at": f"{TODAY}T0{i}:00:00", "company_key": "k"} for i in range(3)}
        self.assertEqual(pick([m("a_x"), m("b_x", 65)], attempts=used), ["a_x"])
        used["k_3"] = {"outcome": "prepped", "at": f"{TODAY}T09:00:00", "company_key": "k"}
        self.assertEqual(pick([m("a_x")], attempts=used), [])

    def test_finished_never_retried_failures_wait(self):
        attempts = {"a_x": {"outcome": "ineligible", "at": "2026-10-01T09:00:00"},
                    "b_x": {"outcome": "failed", "at": "2026-12-03T09:00:00"},
                    "c_x": {"outcome": "unreadable", "at": "2026-11-20T09:00:00"}}
        self.assertEqual(pick([m("a_x"), m("b_x"), m("c_x", 61)], attempts=attempts), ["c_x"])

    def test_odd_keys_never_reach_a_command_line(self):
        self.assertEqual(pick([m("a_x; rm -rf ~"), m("--help"), m("ok_x")]), ["ok_x"])


class SwitchAndPush(unittest.TestCase):
    def test_off_file_beats_the_config(self):
        with tempfile.TemporaryDirectory() as d:
            off = Path(d) / "autoprep.off"
            self.assertTrue(autoprep.is_on({"enabled": True}, off))
            off.write_text("")
            self.assertFalse(autoprep.is_on({"enabled": True}, off))
            self.assertFalse(autoprep.is_on({"enabled": False}, Path(d) / "none"))

    def test_push_names_company_and_title_only(self):
        r = [{"outcome": "prepped", "company": "Acme", "title": "SWE Intern", "open_questions": 1, "note": "secret note"},
             {"outcome": "unreadable", "company": "Meta", "title": "PM Intern", "note": "x"},
             {"outcome": "ineligible", "company": "Zed", "title": "Intern", "note": "grad 2027"}]
        push = autoprep.summary_push(r, "https://d/review")
        self.assertEqual(push["title"], "Scout: 1 kit ready to review")
        self.assertIn("Ready: Acme | SWE Intern (1 to answer)", push["message"])
        self.assertIn("Needs you: Meta | PM Intern (unreadable)", push["message"])
        self.assertNotIn("secret note", push["message"])
        self.assertIsNone(autoprep.summary_push([], None))


class Schedule(unittest.TestCase):
    def test_one_run_per_configured_hour_and_nothing_near_the_morning_brief(self):
        job = autoprep.schedule_plist(autoprep.load_config(), Path("/x/scout"), "/x/scout/.venv/bin/python")
        self.assertEqual(job["ProgramArguments"], ["/x/scout/.venv/bin/python", "-m", "scout.autoprep", "run"])
        self.assertEqual(job["WorkingDirectory"], "/x/scout")
        self.assertFalse(job["RunAtLoad"])
        hours = [t["Hour"] for t in job["StartCalendarInterval"]]
        self.assertEqual(len(hours), 6)
        self.assertTrue(all(8 <= h <= 23 for h in hours))
        self.assertIn("/opt/homebrew/bin", job["EnvironmentVariables"]["PATH"])


class Shipped(unittest.TestCase):
    def test_ships_switched_off_with_no_general_shell(self):
        import subprocess, yaml
        got = subprocess.run(["git", "show", "HEAD:config/autoprep.yaml"], cwd=ROOT, capture_output=True, text=True)
        config = yaml.safe_load(got.stdout) if got.returncode == 0 else autoprep.load_config()
        self.assertFalse(config["enabled"], "the committed config stays off; `autoprep on` is a local choice")
        self.assertNotIn("Bash", config["allowed_tools"])
        self.assertTrue(all(t.startswith("Bash(") for t in config["allowed_tools"] if "Bash" in t))

    def test_command_never_asks_never_submits_always_reports(self):
        text = (ROOT / ".claude" / "commands" / "autoprep.md").read_text(encoding="utf-8")
        self.assertIn("Never ask a question", text)
        self.assertIn("Nothing here submits an application", text)
        self.assertIn("data/autoprep/<key>.json", text)
        self.assertIsNone(re.search("[–—]", text))


if __name__ == "__main__":
    unittest.main()
