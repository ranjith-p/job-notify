"""Tests for the truncated-archive heal path (2026-12-05).

A run whose fetches are walled archives stamped 500-char
snippets. The heal path upgrades them later, under one narrow
rule everywhere it applies: an existing file may be replaced
only when it is stamped Truncated, the replacement is not
truncated, and it is longer. Covered here:

- jd_store.save_jd: write-once by default; the heal overwrite
  honoured and refused in the right cases; Captured preserved
  across a heal; read_archived_jd round-trip.
- push_jds._should_copy: "new" / "heal" / "" decisions.
- job_alert.heal_truncated_archives: the cross-run queue
  rebuilds jobs from stamped files, re-enriches them (the
  network call is faked) and stages healed texts with their
  original Captured time.

Run:  python3 -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("JD_STORE_DIR", tempfile.mkdtemp())

import jd_store  # noqa: E402
import push_jds  # noqa: E402

SNIPPET = "Ein kurzer Ausschnitt der Stellenbeschreibung…"
FULL = ("Die vollständige Stellenbeschreibung mit allen Aufgaben, "
        "Anforderungen und Benefits des Unternehmens.")


def _save(store, **kw):
    os.environ["JD_STORE_DIR"] = str(store)
    base = dict(job_id="1234567890", title="Data Analyst",
                company="Heal GmbH", location="Berlin, Germany",
                url="https://www.adzuna.de/land/ad/1234567890",
                source="adzuna", score=5, full_text=SNIPPET,
                truncated=True)
    base.update(kw)
    return jd_store.save_jd(**base)


class SaveJdHealTests(unittest.TestCase):

    def setUp(self):
        self.store = Path(tempfile.mkdtemp())
        self.target = self.store / "1234567890.md"

    def test_write_once_by_default(self):
        self.assertTrue(_save(self.store))
        self.assertFalse(_save(self.store, full_text=FULL,
                               truncated=False))
        self.assertIn("Truncated: yes",
                      self.target.read_text(encoding="utf-8"))

    def test_heal_overwrite_replaces_snippet(self):
        self.assertTrue(_save(self.store))
        before = jd_store.read_archived_jd(self.target)
        self.assertTrue(_save(self.store, full_text=FULL,
                              truncated=False,
                              overwrite_truncated=True))
        after = jd_store.read_archived_jd(self.target)
        self.assertFalse(after["truncated"])
        self.assertEqual(after["body"], FULL)
        # The posting's arrival time survives the heal.
        self.assertEqual(after["headers"]["Captured"],
                         before["headers"]["Captured"])

    def test_heal_refused_when_existing_is_full(self):
        self.assertTrue(_save(self.store, full_text=FULL,
                              truncated=False))
        self.assertFalse(_save(self.store, full_text=FULL + " Mehr.",
                               truncated=False,
                               overwrite_truncated=True))

    def test_heal_refused_when_new_text_not_longer(self):
        self.assertTrue(_save(self.store))
        self.assertFalse(_save(self.store, full_text="Kurz.",
                               truncated=False,
                               overwrite_truncated=True))
        self.assertTrue(jd_store.read_archived_jd(
            self.target)["truncated"])

    def test_heal_refused_when_new_text_truncated(self):
        self.assertTrue(_save(self.store))
        self.assertFalse(_save(self.store,
                               full_text=SNIPPET + " Mehr Text hier.",
                               truncated=True,
                               overwrite_truncated=True))


class ShouldCopyTests(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.src = self.tmp / "src.md"
        self.dest = self.tmp / "dest.md"

    def _write(self, path, body, truncated):
        head = ("Job ID: 1\nTitle: T\n"
                + ("Truncated: yes (Adzuna API snippet only; "
                   "full JD could not be fetched)\n"
                   if truncated else ""))
        path.write_text(head + "\n" + body + "\n", encoding="utf-8")

    def test_new_when_dest_missing(self):
        self._write(self.src, FULL, truncated=False)
        self.assertEqual(push_jds._should_copy(self.src, self.dest),
                         "new")

    def test_heal_when_dest_truncated_and_src_full(self):
        self._write(self.dest, SNIPPET, truncated=True)
        self._write(self.src, FULL, truncated=False)
        self.assertEqual(push_jds._should_copy(self.src, self.dest),
                         "heal")

    def test_skip_when_dest_full(self):
        self._write(self.dest, FULL, truncated=False)
        self._write(self.src, FULL + " Noch mehr.", truncated=False)
        self.assertEqual(push_jds._should_copy(self.src, self.dest),
                         "")

    def test_skip_when_src_still_truncated(self):
        self._write(self.dest, SNIPPET, truncated=True)
        self._write(self.src, SNIPPET + " x", truncated=True)
        self.assertEqual(push_jds._should_copy(self.src, self.dest),
                         "")


class HealQueueTests(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.heal_dir = self.tmp / "jd_texts"
        self.heal_dir.mkdir()
        self.store = self.tmp / "jd_archive"
        self.store.mkdir()
        snippet_file = (
            "Job ID: 1234567890\nTitle: Data Analyst\n"
            "Company: Heal GmbH\nLocation: Berlin, Germany\n"
            "URL: https://www.adzuna.de/land/ad/1234567890\n"
            "Source: adzuna\nCaptured: 2026-12-05T10:00:00+01:00\n"
            "Score: 5/10\n"
            "Truncated: yes (Adzuna API snippet only; "
            "full JD could not be fetched)\n\n" + SNIPPET + "\n")
        (self.heal_dir / "1234567890.md").write_text(
            snippet_file, encoding="utf-8")
        full_file = snippet_file.replace(
            "Truncated: yes (Adzuna API snippet only; "
            "full JD could not be fetched)\n", "").replace(
            SNIPPET, FULL)
        (self.heal_dir / "2222222222.md").write_text(
            full_file.replace("1234567890", "2222222222"),
            encoding="utf-8")
        os.environ["JD_HEAL_DIR"] = str(self.heal_dir)
        os.environ["JD_STORE_DIR"] = str(self.store)
        for key in ("ADZUNA_APP_ID", "ADZUNA_APP_KEY",
                    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                    "GROQ_API_KEY", "CANDIDATE_PROFILE"):
            os.environ.setdefault(key, "test")
        import job_alert
        self.job_alert = job_alert
        self.seen = []

        def fake_enrich(job, details_first=False):
            self.seen.append((job, details_first))
            return {"description": FULL, "full_text": FULL,
                    "german_context": "", "truncated": False}
        self._orig_enrich = job_alert.enrich_description
        job_alert.enrich_description = fake_enrich
        self._orig_sleep = job_alert.time.sleep
        job_alert.time.sleep = lambda *_a: None
        self.addCleanup(self._restore)

    def _restore(self):
        self.job_alert.enrich_description = self._orig_enrich
        self.job_alert.time.sleep = self._orig_sleep

    def test_queue_heals_only_stamped_files(self):
        self.job_alert.heal_truncated_archives()
        staged = self.store / "1234567890.md"
        self.assertTrue(staged.exists())
        archived = jd_store.read_archived_jd(staged)
        self.assertFalse(archived["truncated"])
        self.assertEqual(archived["body"], FULL)
        # Original Captured and Score carried over.
        self.assertEqual(archived["headers"]["Captured"],
                         "2026-12-05T10:00:00+01:00")
        self.assertEqual(archived["headers"]["Score"], "5/10")
        # The unstamped file was never re-fetched.
        self.assertEqual(len(self.seen), 1)
        job, details_first = self.seen[0]
        self.assertTrue(details_first)
        self.assertEqual(job["redirect_url"],
                         "https://www.adzuna.de/land/ad/1234567890")
        self.assertEqual(job["description"], SNIPPET)


if __name__ == "__main__":
    unittest.main()
