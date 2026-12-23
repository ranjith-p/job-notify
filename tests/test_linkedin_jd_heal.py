import os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GROQ_API_KEY", "CANDIDATE_PROFILE"):
    os.environ.setdefault(_k, "test")
import linkedin_alert

STAMPED = """Job ID: 4502005606
Title: Data Scientist
Company: Acme
Location: Berlin, Germany
URL: https://www.linkedin.com/jobs/view/4502005606/
Captured: 2026-12-17T17:43:10+01:00
Score: 7/10
Truncated: yes (browser structured extraction only; full JD not captured)

Short summary body.
"""

class LinkedInHealTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.heal = root / "heal"; self.heal.mkdir()
        self.store = root / "store"; self.store.mkdir()
        (self.heal / "4502005606.md").write_text(STAMPED)
        os.environ["JD_HEAL_DIR"] = str(self.heal)
        os.environ["JD_STORE_DIR"] = str(self.store)
    def tearDown(self):
        self.tmp.cleanup()
    def test_heals_clipped_linkedin_archive(self):
        full = "Full JD text. " * 200
        with mock.patch.object(linkedin_alert, "fetch_job_details", return_value={"full_text": full, "apply_url": "https://example.com/apply/4502005606"}), \
             mock.patch.object(linkedin_alert.time, "sleep", lambda *_: None):
            linkedin_alert.heal_truncated_archives()
        out = (self.store / "4502005606.md").read_text()
        self.assertIn("Full JD text.", out)
        self.assertNotIn("Truncated: yes", out)
        self.assertIn("Captured: 2026-12-17T17:43:10+01:00", out)
        self.assertIn("Apply URL: https://example.com/apply/4502005606", out)
    def test_short_fetch_stays_clipped(self):
        with mock.patch.object(linkedin_alert, "fetch_job_details", return_value={"full_text": "tiny", "apply_url": None}), \
             mock.patch.object(linkedin_alert.time, "sleep", lambda *_: None):
            linkedin_alert.heal_truncated_archives()
        self.assertFalse((self.store / "4502005606.md").exists())

if __name__ == "__main__":
    unittest.main()
