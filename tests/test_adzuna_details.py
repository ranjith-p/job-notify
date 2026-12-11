"""Tests for the Adzuna full-JD extraction fix (2026-12-11).

Measured on the 62 stamped truncated archives that day: the
/details/<id> page serves the complete JD in a
<section class="adp-body ..."> block (60 of 62 recoverable, the
other 2 answer 410 Gone), the bot headers get 403 there while the
browser headers get 200, and the heal queue always retried the
same first files so dead postings blocked newer archives.

Covered here:
- extract_adzuna_details_description: adp-body section, az_details
  embed fallback, no false positive on a bot-wall page.
- _extract_full_text: adp-body beats the anchored window (no
  similar-jobs or footer text), anchored window starts at the
  snippet's real start, error pages without an anchor are refused.
- _fetch_posting_page: browser headers first on Adzuna hosts, bot
  headers first elsewhere.
- enrich_description: details page tried before the redirect chain
  by default.
- _heal_batch: newest first, rotation moves past a dead head.

Run:  python3 -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("JD_STORE_DIR", tempfile.mkdtemp())
for key in ("ADZUNA_APP_ID", "ADZUNA_APP_KEY", "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID", "GROQ_API_KEY", "CANDIDATE_PROFILE"):
    os.environ.setdefault(key, "test")

import job_alert  # noqa: E402

SNIPPET = ("Gestalte mit uns die Zukunft unserer digitalen Angebote! "
           "Daten spielen eine entscheidende Rolle bei der "
           "Weiterentwicklung unserer Plattformen. Als Data "
           "Integration Specialist unterstuetzt du uns dabei, "
           "unterschiedliche Datenquellen zu verknuepfen und eine "
           "zuverlaessige Datenbasis aufzubauen, damit unsere "
           "Datenplattform weiterentwickelt werden kann und alle "
           "Teams mit sauberen Daten arbeiten koennen. Du bringst "
           "Erfahrung mit SQL und Python mit und hast Freude an "
           "der Arbeit mit modernen Datenpipelines in der Cloud…")

FULL_BODY = (
    "<p>Gestalte mit uns die Zukunft unserer digitalen Angebote! "
    "Daten spielen eine entscheidende Rolle bei der Weiterentwicklung "
    "unserer Plattformen.</p>"
    "<p><strong>Aufgaben</strong></p>"
    "<ul><li>Du baust Datenpipelines mit SQL und Python.</li>"
    "<li>Du entwickelst unsere Datenplattform weiter.</li></ul>"
    "<p><strong>Dein Profil</strong></p>"
    "<p>Du bringst Erfahrung mit SQL, Python und Cloud-Diensten mit "
    "und arbeitest gern im Team an modernen Datenprodukten. Du hast "
    "ein abgeschlossenes Studium der Informatik, Mathematik oder "
    "einer vergleichbaren Fachrichtung und mindestens zwei Jahre "
    "Berufserfahrung in der Datenintegration oder im Data "
    "Engineering gesammelt.</p>"
    "<p><strong>Wir bieten</strong></p>"
    "<p>Ein unbefristetes Arbeitsverhaeltnis, flexible Arbeitszeiten, "
    "Homeoffice-Moeglichkeiten, ein modernes Buero in Koeln und "
    "vielfaeltige Weiterbildungsangebote fuer deine berufliche "
    "Entwicklung in einem wachsenden Daten-Team.</p>")

DETAILS_PAGE = (
    "<html><head><title>Data Integration Specialist - adzuna.de"
    "</title></head><body>"
    "<div>Aehnliche Jobs: Senior Data Engineer, Data Analyst</div>"
    '<section class="adp-body mx-4 mb-4 text-sm md:mx-0">'
    + FULL_BODY +
    "</section>"
    "<footer>© 2026 ADZUNA LTD Australien Belgien Brasilien</footer>"
    "</body></html>")

WALL_PAGE = ("<html><head><title>Zugriff verweigert</title></head>"
             "<body>Zugriff verweigert. Bitte waehlen Sie Ihr Land: "
             "Deutschland Oesterreich Schweiz Frankreich Italien "
             "Spanien Polen Niederlande Belgien Kanada USA</body></html>")


class ExtractDetailsTests(unittest.TestCase):

    def test_adp_body_section(self):
        desc = job_alert.extract_adzuna_details_description(DETAILS_PAGE)
        self.assertIn("Aufgaben", desc)
        self.assertIn("Dein Profil", desc)
        self.assertNotIn("Aehnliche Jobs", desc)
        self.assertNotIn("ADZUNA LTD", desc)

    def test_az_details_embed_fallback(self):
        page = ('<script type="text/javascript">'
                'window["az_details"] = {"id": "123", '
                '"description": "<p>Volle Stellenbeschreibung mit '
                'allen Aufgaben und Anforderungen des Teams.</p>"};'
                "</script>")
        desc = job_alert.extract_adzuna_details_description(page)
        self.assertIn("Volle Stellenbeschreibung", desc)

    def test_wall_page_has_no_description(self):
        self.assertIsNone(
            job_alert.extract_adzuna_details_description(WALL_PAGE))


class ExtractFullTextTests(unittest.TestCase):

    def test_adp_body_beats_anchored_window(self):
        found, _scan = job_alert._extract_full_text(
            DETAILS_PAGE, SNIPPET, 200)
        self.assertIn("Aufgaben", found)
        self.assertNotIn("Aehnliche Jobs", found)
        self.assertNotIn("©", found)

    def test_adp_body_counts_under_404(self):
        found, _scan = job_alert._extract_full_text(
            DETAILS_PAGE, SNIPPET, 404)
        self.assertIn("Aufgaben", found)

    def test_wall_page_refused(self):
        found, scan = job_alert._extract_full_text(
            WALL_PAGE, SNIPPET, 403)
        self.assertIsNone(found)
        self.assertIsNone(scan)

    def test_anchored_window_starts_at_snippet_start(self):
        page = ("<html><body><div>Navigation Startseite Jobs "
                "Unternehmen</div><div>" + SNIPPET.rstrip("…") +
                " Weitere Aufgaben und Anforderungen folgen hier "
                "mit vielen Details zum Team und zur Rolle, damit "
                "der Text deutlich laenger ist als der Ausschnitt "
                "und die Extraktion ihn als Volltext akzeptiert. "
                "Noch mehr Text ueber Benefits und Standort."
                "</div></body></html>")
        found, _scan = job_alert._extract_full_text(page, SNIPPET, 200)
        self.assertTrue(found.startswith("Gestalte mit uns"))


class FakeResp:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text


class FetchOrderTests(unittest.TestCase):

    def setUp(self):
        self.calls = []
        self._orig = job_alert._get_page

        def fake_get(url, headers):
            self.calls.append((url, headers))
            return FakeResp(200, DETAILS_PAGE)
        job_alert._get_page = fake_get
        self.addCleanup(self._restore)

    def _restore(self):
        job_alert._get_page = self._orig

    def test_browser_headers_first_on_adzuna(self):
        job_alert._fetch_posting_page(
            "https://www.adzuna.de/details/1234567890")
        self.assertEqual(len(self.calls), 1)
        self.assertIs(self.calls[0][1], job_alert._BROWSER_HEADERS)

    def test_bot_headers_first_on_employer(self):
        job_alert._fetch_posting_page(
            "https://www.stepstone.de/stellenangebote--123.html")
        self.assertEqual(len(self.calls), 1)
        self.assertIs(self.calls[0][1], job_alert._BOT_HEADERS)


class EnrichOrderTests(unittest.TestCase):

    def test_details_page_first_by_default(self):
        seen = []
        orig_fetch = job_alert._fetch_posting_page

        def fake_fetch(url):
            seen.append(url)
            if "/details/" in url:
                return FakeResp(200, DETAILS_PAGE)
            return FakeResp(403, WALL_PAGE)
        job_alert._fetch_posting_page = fake_fetch
        try:
            job = {"id": "1234567890", "title": "Data Integration",
                   "redirect_url":
                       "https://www.adzuna.de/land/ad/1234567890",
                   "description": SNIPPET}
            out = job_alert.enrich_description(job)
        finally:
            job_alert._fetch_posting_page = orig_fetch
        self.assertFalse(out["truncated"])
        self.assertIn("Aufgaben", out["full_text"])
        # The redirect chain was never needed.
        self.assertEqual(seen,
                         ["https://www.adzuna.de/details/1234567890"])


class HealBatchTests(unittest.TestCase):

    def _pending(self, n):
        return [{"headers": {"Job ID": str(i),
                             "Captured": f"2026-12-{i:02d}T10:00:00+01:00"},
                 "body": SNIPPET, "truncated": True}
                for i in range(1, n + 1)]

    def test_newest_first(self):
        batch = job_alert._heal_batch(self._pending(20), now_epoch=0)
        ids = [a["headers"]["Job ID"] for a in batch]
        self.assertEqual(ids[0], "20")
        self.assertEqual(len(ids), job_alert.HEAL_PER_RUN)

    def test_rotation_moves_past_dead_head(self):
        pending = self._pending(20)
        first = [a["headers"]["Job ID"]
                 for a in job_alert._heal_batch(pending, now_epoch=0)]
        later = [a["headers"]["Job ID"]
                 for a in job_alert._heal_batch(pending,
                                                now_epoch=1800)]
        self.assertNotEqual(first, later)

    def test_small_queue_returned_whole(self):
        batch = job_alert._heal_batch(self._pending(3), now_epoch=0)
        self.assertEqual(len(batch), 3)


if __name__ == "__main__":
    unittest.main()
