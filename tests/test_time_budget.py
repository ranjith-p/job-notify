"""Tests for the run time budget (2026-12-15, run #5507).

That run was killed by the workflow step's 25-minute timeout
mid-scoring: no alerts sent, no state saved, same pile next run.
The script now budgets itself: scoring stops at
ALERT_BUDGET_SECONDS and the remaining candidates defer through
the existing cursor pinning; healing runs after alerts and stops
by HEAL_DEADLINE_SECONDS. Covered here with the network and
Groq faked:

- budget expiry mid-batch: scored jobs still send, the rest
  defer, state saves with the cursor pinned before the earliest
  deferred job.
- main() order: run() before heal_truncated_archives().
- heal queue stops at its deadline without fetching.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

for _k in ("ADZUNA_APP_ID", "ADZUNA_APP_KEY", "TELEGRAM_BOT_TOKEN",
           "TELEGRAM_CHAT_ID", "GROQ_API_KEY", "CANDIDATE_PROFILE"):
    os.environ.setdefault(_k, "test")
os.environ.setdefault("JD_STORE_DIR", tempfile.mkdtemp())

import job_alert  # noqa: E402


def _job(i, created):
    return {"id": str(1000 + i), "title": f"Data Scientist {i}",
            "company": {"display_name": f"Co {i}"},
            "location": {"display_name": "Berlin, Germany"},
            "created": created,
            "redirect_url": f"https://www.adzuna.de/details/{1000+i}",
            "description": "snippet…"}


class TimeBudgetTests(unittest.TestCase):

    def test_budget_expiry_sends_scored_and_defers_rest(self):
        base = datetime.now(timezone.utc) - timedelta(hours=2)
        created = [(base + timedelta(minutes=i)).strftime(
            "%Y-%m-%dT%H:%M:%SZ") for i in range(5)]
        jobs = [_job(i, created[i]) for i in range(5)]
        state = {"last_seen_iso": (base - timedelta(hours=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"), "recent_ids": []}
        saved = {}
        state_file = Path(tempfile.mkdtemp()) / "combined.json"
        state_file.write_text("{}", encoding="utf-8")
        sent = []
        # Budget allows the first two candidates, then expires.
        checks = iter([False, False, True, True, True])

        def fake_past_deadline(limit):
            return next(checks, True)

        with mock.patch.object(job_alert, "load_state",
                               return_value=state), \
             mock.patch.object(job_alert, "fetch_jobs",
                               side_effect=lambda loc: jobs
                               if loc is None else []), \
             mock.patch.object(job_alert, "enrich_description",
                               return_value={
                                   "description": "full jd",
                                   "full_text": "full jd",
                                   "german_context": "",
                                   "truncated": False}), \
             mock.patch.object(job_alert, "score_job_match",
                               return_value={"match_score": 8,
                                             "german_requirement":
                                             "Not mentioned"}), \
             mock.patch.object(job_alert, "send_batch_header"), \
             mock.patch.object(job_alert, "send_telegram",
                               side_effect=lambda label, job, m:
                               sent.append(job["id"])), \
             mock.patch.object(job_alert.jd_store, "save_jd"), \
             mock.patch.object(job_alert, "STATE_FILE", state_file), \
             mock.patch.object(job_alert, "save_state",
                               side_effect=lambda path, st:
                               saved.update(st)), \
             mock.patch.object(job_alert, "_past_deadline",
                               side_effect=fake_past_deadline), \
             mock.patch.object(job_alert.time, "sleep"):
            job_alert.run()

        self.assertEqual(sent, ["1000", "1001"])
        # Cursor stays at the last scored job, so the deferred
        # 1002..1004 are new again next run; scored ids remembered.
        self.assertEqual(saved["last_seen_iso"], created[1])
        self.assertEqual(saved["recent_ids"], ["1000", "1001"])

    def test_main_runs_alerts_before_healing(self):
        order = []
        with mock.patch.object(job_alert, "run",
                               side_effect=lambda: order.append("run")), \
             mock.patch.object(job_alert, "heal_truncated_archives",
                               side_effect=lambda: order.append("heal")):
            job_alert.main()
        self.assertEqual(order, ["run", "heal"])

    def test_heal_queue_stops_at_deadline(self):
        heal_dir = Path(tempfile.mkdtemp())
        (heal_dir / "1.md").write_text("x", encoding="utf-8")
        archived = {"truncated": True,
                    "headers": {"Job ID": "1", "Title": "Data Scientist",
                                "URL": "https://www.adzuna.de/details/1",
                                "Captured": "2026-12-15T08:00:00Z"},
                    "body": "snippet…"}
        with mock.patch.dict(os.environ, {"JD_HEAL_DIR": str(heal_dir)}), \
             mock.patch.object(job_alert.jd_store, "read_archived_jd",
                               return_value=archived), \
             mock.patch.object(job_alert, "_past_deadline",
                               return_value=True), \
             mock.patch.object(job_alert, "enrich_description") as enrich:
            job_alert.heal_truncated_archives()
        enrich.assert_not_called()


if __name__ == "__main__":
    unittest.main()
