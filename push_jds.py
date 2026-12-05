"""
Push archived JDs from jd_archive/ into the job-hunt-data repo.

The alert scripts (job_alert.py / linkedin_alert.py) archive every
scored job's full JD into the local jd_archive/ directory during a run
(see jd_store.py). This script is the second half of that pipeline: run
by the workflows right after the alert script, it clones job-hunt-data,
copies any jd_archive/*.md files that are not already in its jd_texts/
directory, commits them, and pushes. One exception to the write-once
rule: a staged full text replaces a target that is still a stamped
Truncated snippet (the heal path - see _should_copy).

Design rules:
- Opt-in: without a JOB_HUNT_DATA_TOKEN environment variable this is a
  no-op (prints one line, exits 0).
- Best-effort: the archive must never fail an alert workflow, so every
  failure path prints a warning and exits 0. Files left in jd_archive/
  are simply not archived this run (each run starts from a fresh
  checkout anyway, and the scans' own pipeline keeps jd_texts/ fed).
- The token is only ever read from the environment and embedded in the
  clone URL; it is scrubbed from any output before printing.
- The repo URL can be overridden with JOB_HUNT_REPO_URL (used by the
  local end-to-end test against a bare repo); when set, it is used
  verbatim instead of the token URL.

Standard library + the git CLI only.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ARCHIVE_DIR = Path(__file__).parent / "jd_archive"
REPO_SLUG = "ranjith-p/job-hunt-data"
GIT_NAME = "job-notify-bot"
GIT_EMAIL = "actions@github.com"


def _scrub(text: str, token: str) -> str:
    """Remove the token from any text before it reaches the logs."""
    if token:
        text = text.replace(token, "***")
        text = text.replace(f"x-access-token:{token}@", "x-access-token:***@")
    return text


def _git(args: list[str], cwd: Path, token: str) -> subprocess.CompletedProcess:
    """Run a git command, capturing output with the token scrubbed."""
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=120,
    )
    if result.stdout:
        print(_scrub(result.stdout.rstrip(), token))
    if result.stderr:
        print(_scrub(result.stderr.rstrip(), token), file=sys.stderr)
    return result


def _should_copy(src: Path, dest: Path) -> str:
    """Decide what to do with one staged archive file.

    Returns "new" (no target yet), "heal" (the target is a stamped
    Truncated snippet and the staged file is a longer full text:
    the one sanctioned overwrite, mirroring jd_store's heal rule),
    or "" (leave the target untouched - write-once)."""
    if not dest.exists():
        return "new"
    try:
        dest_text = dest.read_text(encoding="utf-8")
        src_text = src.read_text(encoding="utf-8")
    except OSError:
        return ""
    if "Truncated: yes" not in dest_text.split("\n\n", 1)[0]:
        return ""
    if "Truncated: yes" in src_text.split("\n\n", 1)[0]:
        return ""
    src_body = src_text.partition("\n\n")[2].strip()
    dest_body = dest_text.partition("\n\n")[2].strip()
    return "heal" if len(src_body) > len(dest_body) else ""


def _push_with_retry(clone: Path, token: str) -> bool:
    """Push; on failure fetch + rebase once and retry. True on success."""
    if _git(["push", "origin", "HEAD:main"], cwd=clone, token=token).returncode == 0:
        return True
    print("push_jds: push failed - fetching and rebasing onto latest main, then retrying")
    if _git(["fetch", "origin", "main"], cwd=clone, token=token).returncode != 0:
        return False
    if _git(["rebase", "origin/main"], cwd=clone, token=token).returncode != 0:
        _git(["rebase", "--abort"], cwd=clone, token=token)
        return False
    return _git(["push", "origin", "HEAD:main"], cwd=clone, token=token).returncode == 0


def main() -> int:
    token = os.environ.get("JOB_HUNT_DATA_TOKEN", "").strip()
    if not token:
        print("push_jds: JOB_HUNT_DATA_TOKEN is not set - skipping JD archive push")
        return 0

    try:
        files = sorted(ARCHIVE_DIR.glob("*.md")) if ARCHIVE_DIR.is_dir() else []
        if not files:
            print("push_jds: no archived JDs in jd_archive/ - nothing to push")
            return 0

        repo_url = os.environ.get("JOB_HUNT_REPO_URL", "").strip()
        if not repo_url:
            repo_url = f"https://x-access-token:{token}@github.com/{REPO_SLUG}.git"

        with tempfile.TemporaryDirectory(prefix="job-hunt-data-") as tmp:
            clone = Path(tmp) / "repo"
            result = _git(["clone", "--depth", "1", repo_url, str(clone)],
                          cwd=Path(tmp), token=token)
            if result.returncode != 0:
                print("push_jds: WARNING clone of job-hunt-data failed - "
                      "skipping JD archive push this run")
                return 0

            jd_texts = clone / "jd_texts"
            jd_texts.mkdir(parents=True, exist_ok=True)
            copied = 0
            healed = 0
            for src in files:
                dest = jd_texts / src.name
                action = _should_copy(src, dest)
                if not action:
                    continue  # write-once, same rule as the archive itself
                shutil.copyfile(src, dest)
                if action == "heal":
                    healed += 1
                else:
                    copied += 1
            if copied == 0 and healed == 0:
                print("push_jds: all archived JDs already exist in "
                      "job-hunt-data/jd_texts - nothing to push")
                return 0

            _git(["config", "user.name", GIT_NAME], cwd=clone, token=token)
            _git(["config", "user.email", GIT_EMAIL], cwd=clone, token=token)
            _git(["add", "jd_texts"], cwd=clone, token=token)
            staged = _git(["diff", "--cached", "--quiet"], cwd=clone, token=token)
            if staged.returncode == 0:
                print("push_jds: nothing staged after copy - nothing to push")
                return 0
            msg = f"job-notify JDs: +{copied} new"
            if healed:
                msg += f", {healed} healed"
            commit = _git(["commit", "-m", msg],
                          cwd=clone, token=token)
            if commit.returncode != 0:
                print("push_jds: WARNING commit failed - skipping JD archive push this run")
                return 0

            if _push_with_retry(clone, token):
                print(f"push_jds: pushed {copied} new JD(s) and "
                      f"{healed} healed JD(s) to job-hunt-data/jd_texts")
            else:
                print("push_jds: WARNING push failed after rebase retry - "
                      "skipping JD archive push this run")
            return 0
    except Exception as exc:  # noqa: BLE001
        print(f"push_jds: WARNING unexpected failure: {_scrub(str(exc), token)} "
              "- skipping JD archive push this run", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
