"""Tests for the separate Adzuna apply_url field.

Measured 2026-12-23: an Adzuna details page carries "Apply for this
job" anchors to a signed /land/ad/<id>?aztt=... redirect; the bare
/land/ad/<id> without signed parameters answers Page not found, and
the signed href lands (HTTP redirect or meta-refresh interstitial)
on another board or the employer posting. So enrichment parses the
signed href from the details page it already fetches, resolves it
once to the final destination, and stores that as apply_url. A
walled resolution falls back to the signed href; a bare land/ad URL
is never stored or fetched.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("JD_STORE_DIR", tempfile.mkdtemp())
for key in ("ADZUNA_APP_ID", "ADZUNA_APP_KEY", "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID", "GROQ_API_KEY", "CANDIDATE_PROFILE"):
    os.environ.setdefault(key, "test")

import job_alert  # noqa: E402

SIGNED = ("https://www.adzuna.de/land/ad/6017990449"
          "?aztt=token&from_adp=1&v=ABC&se=")
DETAILS_URL = "https://www.adzuna.de/details/6017990449"
SNIPPET = ("AI Engineer gesucht fuer unsere Plattform in Hamburg. "
           "Du baust Modelle mit Python und bringst Erfahrung mit "
           "Machine Learning, Datenpipelines und Cloud-Diensten mit. "
           "Wir bieten ein starkes Team und flexible Arbeit…")
FULL_BODY = (
    "<p>AI Engineer gesucht fuer unsere Plattform in Hamburg.</p>"
    "<p>Aufgaben: Modelle mit Python bauen, Datenpipelines pflegen, "
    "Machine Learning in Produktion bringen und mit dem Team an "
    "neuen Produkten arbeiten. Anforderungen: Erfahrung mit Python, "
    "SQL, Cloud-Diensten und modernen ML-Verfahren, dazu ein "
    "abgeschlossenes Studium oder vergleichbare Erfahrung.</p>"
    "<p>Wir bieten flexible Arbeit, ein starkes Team, Weiterbildung "
    "und ein modernes Buero in Hamburg mit guter Anbindung.</p>")
DETAILS_PAGE = (
    "<html><body>"
    f'<a href="{SIGNED}">Apply for this job</a>'
    '<section class="adp-body">' + FULL_BODY + "</section>"
    f'<a href="{SIGNED}">Apply for this job</a>'
    "</body></html>")


class FakeResp:
    def __init__(self, status_code=200, text="", url=""):
        self.status_code = status_code
        self.text = text
        self.url = url


class ExtractApplyHrefTests(unittest.TestCase):
    def test_signed_land_ad_href(self):
        self.assertEqual(
            job_alert.extract_adzuna_apply_href(DETAILS_PAGE, DETAILS_URL),
            SIGNED)

    def test_similar_job_link_is_not_apply(self):
        page = ('<a href="https://www.adzuna.de/details/123">'
                "Data Scientist</a>")
        self.assertIsNone(
            job_alert.extract_adzuna_apply_href(page, DETAILS_URL))


class ResolveApplyUrlTests(unittest.TestCase):
    def test_meta_refresh_tracker_resolves_to_board(self):
        calls = []

        def fake_get(url, headers, timeout=15):
            calls.append(url)
            if "adzuna.de/land/ad/" in url:
                return FakeResp(
                    200,
                    '<meta http-equiv="refresh" content="0; '
                    'url=https://click.example.net/go?id=42">',
                    url=url)
            return FakeResp(
                200, "<html>board</html>",
                url=("https://germantechjobs.de/jobs/EDEKA-AI-Engineer"
                     "?utm_source=adzuna&utm_medium=adzuna"))
        with mock.patch.object(job_alert, "_get_page", fake_get):
            resolved = job_alert._resolve_apply_url(SIGNED)
        self.assertEqual(
            resolved,
            "https://germantechjobs.de/jobs/EDEKA-AI-Engineer")
        self.assertEqual(len(calls), 2)

    def test_http_redirect_final_url(self):
        def fake_get(url, headers, timeout=15):
            return FakeResp(
                200, "<html>jobware</html>",
                url="https://jobs.jobware.net/v/0057/?jw_id=abc.html")
        with mock.patch.object(job_alert, "_get_page", fake_get):
            self.assertEqual(
                job_alert._resolve_apply_url(SIGNED),
                "https://jobs.jobware.net/v/0057/?jw_id=abc.html")

    def test_wall_falls_back_to_signed_href(self):
        with mock.patch.object(
                job_alert, "_get_page",
                lambda url, headers, timeout=15: FakeResp(
                    403, "Zugriff verweigert", url=url)):
            self.assertEqual(job_alert._resolve_apply_url(SIGNED), SIGNED)

    def test_bare_land_ad_is_never_fetched_or_stored(self):
        with mock.patch.object(job_alert, "_get_page") as get_page:
            self.assertIsNone(job_alert._resolve_apply_url(
                "https://www.adzuna.de/land/ad/6017990449"))
        get_page.assert_not_called()


class EnrichApplyUrlTests(unittest.TestCase):
    def test_details_first_fills_apply_url(self):
        seen = []

        def fake_fetch(url):
            seen.append(url)
            return FakeResp(200, DETAILS_PAGE, url=url)
        job = {"id": "6017990449", "title": "AI Engineer",
               "redirect_url": DETAILS_URL + "?utm_medium=api",
               "description": SNIPPET, "apply_url": None}
        with mock.patch.object(job_alert, "_fetch_posting_page",
                               fake_fetch), \
             mock.patch.object(
                 job_alert, "_resolve_apply_url",
                 return_value="https://germantechjobs.de/jobs/EDEKA") \
                as resolve:
            out = job_alert.enrich_description(job)
        self.assertFalse(out["truncated"])
        self.assertEqual(out["apply_url"],
                         "https://germantechjobs.de/jobs/EDEKA")
        self.assertEqual(job["apply_url"], out["apply_url"])
        resolve.assert_called_once_with(SIGNED)
        # JD came from the details page; the redirect chain was not
        # fetched for the JD.
        self.assertEqual(seen, [DETAILS_URL])


if __name__ == "__main__":
    unittest.main()
