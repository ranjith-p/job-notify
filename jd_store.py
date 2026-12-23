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


TRUNCATED_MARK = "Truncated: yes"


def is_truncated_text(text: str) -> bool:
    """True when an archive file's text carries the Truncated stamp."""
    return TRUNCATED_MARK in text.split("\n\n", 1)[0]


def read_archived_jd(path) -> dict | None:
    """Parse one archive file into {headers, body, truncated}.

    Returns None when the file cannot be read or has no header/body
    split. The heal queue (job_alert) uses this to rebuild a fetchable
    job from a stamped snippet file."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    head, sep, body = text.partition("\n\n")
    if not sep:
        return None
    headers = {}
    for line in head.splitlines():
        if ": " in line:
            key, value = line.split(": ", 1)
            headers[key] = value
    return {"headers": headers, "body": body.strip(),
            "truncated": is_truncated_text(text)}


def save_jd(*, job_id, title, company, location, url, source, score,
            full_text, truncated=False, overwrite_truncated=False,
            captured=None, apply_url=None) -> bool:
    """Write one scored job's full JD to <JD_STORE_DIR>/<job_id>.md.

    File format (identical to the scans' jd_texts files): header lines
    Job ID / Title / Company / Location / URL / Apply URL (only when
    captured) / Source / Captured, plus a
    Score line only when `score` is a real int, plus a Truncated line
    only when `truncated` is true — i.e. when `full_text` is not the
    complete JD but a source snippet that could not be enriched (an
    Adzuna API description that ends in "…"), so downstream tooling can
    tell an honest snippet from a full text instead of trusting it
    blindly. Then a blank line and the JD body verbatim. Captured is the
    current Europe/Berlin time in ISO format with offset. Files are
    write-once: an existing <job_id>.md is never overwritten.

    The single exception is healing: with `overwrite_truncated=True`
    an existing file may be replaced, but only when it is stamped
    Truncated, the new text is NOT truncated, and it is longer than
    the body it replaces. That is how a snippet archived by a run
    whose fetches were walled gets upgraded to the full JD by a
    later retry, without weakening write-once for real full texts.

    Returns True only when a file was actually written. Never raises.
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
        if captured is None:
            captured = datetime.now(ZoneInfo("Europe/Berlin")).isoformat(
                timespec="seconds")
        if target.exists():
            if not overwrite_truncated or truncated:
                return False
            existing = read_archived_jd(target)
            if (existing is None or not existing["truncated"]
                    or len(full_text) <= len(existing["body"])):
                return False
            # A heal upgrades the body, not the posting's history:
            # keep the original Captured time, so downstream arrival
            # ordering still reflects when the job was first seen.
            captured = existing["headers"].get("Captured", captured)
            if not apply_url:
                apply_url = existing["headers"].get("Apply URL")
        header = [
            f"Job ID: {job_id}",
            f"Title: {title or ''}",
            f"Company: {company or ''}",
            f"Location: {location or ''}",
            f"URL: {url or ''}",
        ]
        if apply_url:
            header.append(f"Apply URL: {apply_url}")
        header.extend([
            f"Source: {source}",
            f"Captured: {captured}",
        ])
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
