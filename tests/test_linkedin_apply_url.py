"""Tests for the separate LinkedIn apply_url field.

The field is storage-only: job cards carry it from collection onward,
enrichment fills it from the same guest detail fragment already fetched
for the JD, and jd_store writes it as an Apply URL header when present.
External destinations are decoded out of LinkedIn safety redirects;
explicit Easy Apply stores the LinkedIn job URL; a generic guest Apply
button with no exposed destination stays None.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GROQ_API_KEY",
           "CANDIDATE_PROFILE"):
    os.environ.setdefault(_k, "test")

import jd_store  # noqa: E402
import linkedin_alert  # noqa: E402

JOB_URL = "https://www.linkedin.com/jobs/view/4504884802/"


class ExtractApplyUrlTests(unittest.TestCase):
    def test_safety_redirect_is_decoded_to_employer(self):
        page = """
        <a class="top-card-layout__cta top-card-layout__cta--primary"
           aria-label="Apply on company website"
           href="https://www.linkedin.com/safety/go/?url=https%3A%2F%2Fjobs.example.com%2Fapply%3FjobId%3D1304%26source%3DLinkedIn&amp;urlhash=abc">
          Apply
        </a>
        """
        self.assertEqual(
            linkedin_alert.extract_apply_url(page, JOB_URL),
            "https://jobs.example.com/apply?jobId=1304&source=LinkedIn",
        )

    def test_company_website_modal_link_wins(self):
        page = """
        <button class="top-card-layout__cta--primary">Apply</button>
        <div class="modal">
          <a href="https://careers.example.com/jobs/42/apply">
            Apply on company website
          </a>
        </div>
        """
        self.assertEqual(
            linkedin_alert.extract_apply_url(page, JOB_URL),
            "https://careers.example.com/jobs/42/apply",
        )

    def test_easy_apply_stores_linkedin_job_url(self):
        page = """
        <button class="jobs-apply-button" aria-label="Easy Apply">
          Easy Apply
        </button>
        """
        self.assertEqual(
            linkedin_alert.extract_apply_url(page, JOB_URL), JOB_URL)

    def test_generic_guest_apply_button_stays_none(self):
        page = """
        <button class="top-card-layout__cta--primary">Apply</button>
        <a href="https://www.linkedin.com/login?session_redirect=x">
          Sign in
        </a>
        """
        self.assertIsNone(
            linkedin_alert.extract_apply_url(page, JOB_URL))

    def test_embedded_company_apply_url(self):
        page = """
        <script>{"companyApplyUrl":"https:\\/\\/ats.example.com\\/job\\/7?src=li"}</script>
        <button>Apply</button>
        """
        self.assertEqual(
            linkedin_alert.extract_apply_url(page, JOB_URL),
            "https://ats.example.com/job/7?src=li",
        )

    def test_company_link_is_not_an_apply_link(self):
        page = """
        <a href="https://www.example.com/">Example GmbH</a>
        <button>Apply</button>
        """
        self.assertIsNone(
            linkedin_alert.extract_apply_url(page, JOB_URL))


class JobFieldTests(unittest.TestCase):
    def test_card_carries_apply_url_field(self):
        page = """
        <li data-entity-urn="urn:li:jobPosting:4504884802">
          <a class="base-card__full-link"
             href="https://www.linkedin.com/jobs/view/4504884802?trk=x"></a>
          <h3 class="base-search-card__title">Data Scientist</h3>
          <h4 class="base-search-card__subtitle">PAYBACK</h4>
          <span class="job-search-card__location">Munich, Germany</span>
        </li>
        """
        jobs = linkedin_alert.parse_job_cards(page)
        self.assertEqual(len(jobs), 1)
        self.assertIn("apply_url", jobs[0])
        self.assertIsNone(jobs[0]["apply_url"])

    def test_enrichment_fills_job_and_result(self):
        job = {"id": "4504884802", "url": JOB_URL, "apply_url": None}
        details = {
            "full_text": "Full JD text with German mentioned.",
            "apply_url": "https://jobs.example.com/apply/1304",
        }
        with mock.patch.object(linkedin_alert, "fetch_job_details",
                               return_value=details):
            enriched = linkedin_alert.enrich_description(job)
        self.assertEqual(job["apply_url"], details["apply_url"])
        self.assertEqual(enriched["apply_url"], details["apply_url"])


class JdStoreApplyUrlTests(unittest.TestCase):
    def test_header_written_and_preserved_on_heal(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["JD_STORE_DIR"] = tmp
            base = dict(
                job_id="4504884802", title="Data Scientist",
                company="PAYBACK", location="Munich, Germany",
                url=JOB_URL, source="linkedin", score=8,
            )
            self.assertTrue(jd_store.save_jd(
                **base, full_text="Short snippet.", truncated=True,
                apply_url="https://jobs.example.com/apply/1304"))
            self.assertTrue(jd_store.save_jd(
                **base, full_text="Full JD text. " * 20,
                truncated=False, overwrite_truncated=True,
                apply_url=None))
            archived = jd_store.read_archived_jd(
                Path(tmp) / "4504884802.md")
            self.assertEqual(
                archived["headers"]["Apply URL"],
                "https://jobs.example.com/apply/1304")


if __name__ == "__main__":
    unittest.main()
