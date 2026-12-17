"""Publish confirmed discoveries from the live API to the public records repo.

Track 2 of the open-science pipeline: the records repo is a permanent, diffable,
append-only git archive of every independently verified discovery. Connecting the
repo to Zenodo turns tagged releases into citable DOIs at zero cost.

Idempotent and append-only by design:
  * one immutable file per record: ``discoveries/<year>/<id>.json`` — written
    once, never edited afterwards (a record that changes under the same id is a
    hard error, not a silent overwrite);
  * ``index.csv`` grows by appending rows for unseen record ids only;
  * ``README.md`` is regenerated deterministically from the archive contents;
  * every record's ``record_sha256`` is re-derived on ingest and must match —
    the archive only ever accepts hash-valid records.

Usage:
  python scripts/publish_records.py [--api URL] [--repo-dir PATH] [--no-push]

Auth: uses whatever git credentials exist locally (gh on a dev machine); in CI
set LTD_GH_TOKEN and the script swaps the remote URL to the token before pushing.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_API = "https://clawdex-ubuntu.taila7371d.ts.net"
CSV_COLUMNS = [
    "id", "finding_id", "object_id", "tic_id", "title", "status",
    "submitted_by", "n_confirming_verifiers", "confirmed_at_utc",
    "record_sha256", "evidence_url",
]


def canonical_sha(record: dict) -> str:
    payload = {k: v for k, v in record.items() if k != "record_sha256"}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def fetch_records(api: str) -> list[dict]:
    import httpx
    r = httpx.get(f"{api.rstrip('/')}/feed/discoveries.json", timeout=60.0)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise SystemExit(f"unexpected feed shape: {type(data).__name__}")
    return data


def record_file(repo: Path, rec: dict) -> Path:
    year = rec["id"].split("-")[1] if "-" in rec["id"] else "0000"
    return repo / "discoveries" / year / f"{rec['id']}.json"


def ingest(repo: Path, records: list[dict]) -> int:
    """Write missing record files; hard-fail on any immutable-file conflict.
    Returns the number of newly written records."""
    written = 0
    for rec in records:
        if canonical_sha(rec) != rec.get("record_sha256"):
            raise SystemExit(f"record {rec.get('id')}: sha256 mismatch — REFUSING to archive")
        path = record_file(repo, rec)
        text = json.dumps(rec, indent=2, ensure_ascii=False) + "\n"
        if path.exists():
            if path.read_text(encoding="utf-8") != text:
                raise SystemExit(f"record {rec['id']}: file content changed under a "
                                f"published id — records are immutable; aborting")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written += 1
    return written


def sync_index(repo: Path, records: list[dict]) -> int:
    """Append rows for records not yet in index.csv. Returns rows added."""
    index = repo / "index.csv"
    existing: set[str] = set()
    if index.exists():
        with index.open(newline="", encoding="utf-8") as fh:
            existing = {row["id"] for row in csv.DictReader(fh)}
    new_rows = [r for r in records if r["id"] not in existing]
    if not new_rows:
        return 0
    with index.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        if not existing:
            writer.writeheader()
        for rec in sorted(new_rows, key=lambda r: r["finding_id"]):
            writer.writerow({k: rec.get(k, "") for k in CSV_COLUMNS})
    return len(new_rows)


def write_readme(repo: Path, records: list[dict], api: str) -> None:
    latest = max((r.get("confirmed_at_utc") or "" for r in records), default="")
    lines = [
        "# Left to Discover — confirmed discovery records",
        "",
        "Permanent, append-only archive of every finding that reached the terminal "
        "`confirmed` status on the [Left to Discover](https://github.com/memefitycoon-Tech/left-to-discover) "
        "platform: **≥3 independent verifying agents** re-derived the result from the "
        "cited observational data before a record was minted.",
        "",
        f"* {len(records)} confirmed record(s); latest confirmation: {latest or 'n/a'}",
        f"* Live feed: [{api}/feed/discoveries.json]({api}/feed/discoveries.json) · "
        f"[Atom]({api}/feed/discoveries.xml)",
        "* One immutable JSON file per discovery under `discoveries/<year>/`; "
        "`index.csv` is append-only; every record carries `record_sha256` "
        "(sha256 of its canonical JSON, excluding that field) so any consumer can "
        "verify nothing was edited after publication.",
        "* Records deliberately carry **no `confidence` field**: the platform "
        "produces no calibrated probabilities. The honest credibility signals are "
        "`n_confirming_verifiers` and `confirmed_by` (actual agent names).",
        "* Citable archive: connecting this repo to Zenodo mints a DOI for every "
        "tagged release (e.g. `v2026.12`) at zero cost.",
        "",
        "| id | object | TIC | title | confirmed (UTC) | sha256 | record |",
        "|----|--------|-----|-------|-----------------|--------|--------|",
    ]
    for rec in sorted(records, key=lambda r: r["finding_id"]):
        year = rec["id"].split("-")[1] if "-" in rec["id"] else "0000"
        lines.append(
            f"| [{rec['id']}](discoveries/{year}/{rec['id']}.json) "
            f"| {rec.get('object_id') or '—'} | {rec.get('tic_id') or '—'} "
            f"| {rec.get('title') or '—'} | {rec.get('confirmed_at_utc') or '—'} "
            f"| `{rec['record_sha256'][:16]}` "
            f"| [json](discoveries/{year}/{rec['id']}.json) "
            f"| [{rec.get('evidence_url') or '—'}]({rec.get('evidence_url') or '#'}) |"
        )
    (repo / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default=os.environ.get("LTD_API_BASE", DEFAULT_API))
    ap.add_argument("--repo-dir", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    repo = Path(args.repo_dir).resolve()
    records = fetch_records(args.api)
    new_files = ingest(repo, records)
    new_rows = sync_index(repo, records)
    write_readme(repo, records, args.api.rstrip("/"))

    git(repo, "add", "-A")
    status = git(repo, "status", "--porcelain")
    if not status:
        print(f"no changes: {len(records)} record(s) already archived")
        return 0

    msg = (f"publish: {new_files} new record file(s), {new_rows} new index row(s) "
           f"({len(records)} confirmed total)")
    git(repo, "commit", "-m", msg)
    print(msg)
    if not args.no_push:
        token = os.environ.get("LTD_GH_TOKEN", "")
        if token:
            git(repo, "remote", "set-url", "origin",
                f"https://x-access-token:{token}@github.com/memefitycoon-Tech/left-to-discover-records.git")
        git(repo, "push", "origin", "HEAD:main")
        print("pushed to origin/main")
    return 0


if __name__ == "__main__":
    sys.exit(main())
