"""
JD archive: persist every scored job's full description into the
job-hunt-data repo's jd_texts/ directory, in the same on-disk format the
LinkedIn scans use, so downstream tooling (the SkillMap feed) picks the
files up unchanged.

The archive is strictly best-effort and opt-in: it activates only when
the JD_STORE_DIR environment variable points at an existing directory.
The GitHub workflows set it to the local jd_archive/ staging folder;
push_jds.py then carries the staged files into job-hunt-data at the
end of the run. Every failure is logged and swallowed — archiving must
never break an alert run.
"""

import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_warned_disabled = False


def _store_dir() -> Path | None:
    """Return the archive directory, or None (with a one-time log line)
    when archiving is not configured for this run."""
    global _warned_disabled
    raw = os.environ.get("JD_STORE_DIR", "").strip()
    if raw:
        path = Path(raw)
        if path.is_dir():
            return path
    if not _warned_disabled:
        _warned_disabled = True
        if not raw:
            print("jd_store: JD_STORE_DIR is not set - JD archiving "
                  "disabled for this run", file=sys.stderr)
        else:
            print(f"jd_store: JD_STORE_DIR={raw!r} is not an existing "
                  f"directory - JD archiving disabled for this run",
                  file=sys.stderr)
    return None


def save_jd(*, job_id, title, company, location, url, source, score,
            full_text, truncated=False) -> bool:
    """Write one scored job's full JD to <JD_STORE_DIR>/<job_id>.md.

    File format (identical to the scans' jd_texts files): header lines
    Job ID / Title / Company / Location / URL / Source / Captured, plus a
    Score line only when `score` is a real int, plus a Truncated line
    only when `truncated` is true — i.e. when `full_text` is not the
    complete JD but a source snippet that could not be enriched (an
    Adzuna API description that ends in "…"), so downstream tooling can
    tell an honest snippet from a full text instead of trusting it
    blindly. Then a blank line and the JD body verbatim. Captured is the
    current Europe/Berlin time in ISO format with offset. Files are
    write-once: an existing <job_id>.md is never overwritten.

    Returns True only when a new file was actually written. Never raises.
    """
    try:
        store = _store_dir()
        if store is None:
            return False
        job_id = str(job_id or "").strip()
        if not job_id or "/" in job_id or "\\" in job_id:
            return False
        if not full_text or not full_text.strip():
            return False
        target = store / f"{job_id}.md"
        if target.exists():
            return False
        captured = datetime.now(ZoneInfo("Europe/Berlin")).isoformat(
            timespec="seconds")
        header = [
            f"Job ID: {job_id}",
            f"Title: {title or ''}",
            f"Company: {company or ''}",
            f"Location: {location or ''}",
            f"URL: {url or ''}",
            f"Source: {source}",
            f"Captured: {captured}",
        ]
        # bool is a subclass of int - a True/False "score" would be a
        # bug upstream, not a score worth recording.
        if isinstance(score, int) and not isinstance(score, bool):
            header.append(f"Score: {score}/10")
        if truncated:
            header.append("Truncated: yes (Adzuna API snippet only; "
                          "full JD could not be fetched)")
        body = full_text if full_text.endswith("\n") else full_text + "\n"
        target.write_text("\n".join(header) + "\n\n" + body,
                          encoding="utf-8")
        print(f"jd_store: archived JD for job {job_id} ({source})")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"jd_store: WARNING failed to archive JD for job "
              f"{job_id!r}: {exc}", file=sys.stderr)
        return False
