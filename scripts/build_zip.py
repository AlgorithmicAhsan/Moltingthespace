"""Build the submission ZIP from tracked source + submission/ (cleaned logs), with a secret scan.

    python -m scripts.clean_logs --since <first assessed session start>
    python -m scripts.build_zip                    # -> dist/Moltingthespace_<group>.zip

Never included: .env, logs/, .venv/, databases, caches, .git, PDFs. The build is refused if any
included file contains the Groq key, a stored pilot password, or a secret-looking pattern.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import zipfile
from pathlib import Path

from mas.env import load_env, pilots_from_env
from scripts.clean_logs import known_secrets, pattern_hits

ROOT = Path(__file__).resolve().parents[1]
EXCLUDE_PARTS = {'.git', '.venv', 'venv', 'logs', '__pycache__', 'dist', '.claude', '.pytest_cache'}
EXCLUDE_SUFFIX = {'.sqlite3', '.db', '.sqlite', '.pdf', '.pyc', '.log'}


def tracked_files() -> list[Path]:
    # Committed files only (no --others): untracked files such as private notes must never be packed.
    # Commit anything that belongs in the submission before building.
    try:
        out = subprocess.run(['git', 'ls-files', '--cached'], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        files = [ROOT / f for f in out.splitlines()]
    except (OSError, subprocess.CalledProcessError):
        files = [p for p in ROOT.rglob('*') if p.is_file()]
    files += [p for p in (ROOT / 'submission').rglob('*') if p.is_file()] if (ROOT / 'submission').exists() else []
    keep = []
    for p in files:
        rel = p.relative_to(ROOT)
        hits = EXCLUDE_PARTS.intersection(rel.parts)
        if rel.parts[0] == 'submission':
            hits.discard('logs')   # submission/logs/ = the cleaned logs, a required deliverable (raw logs/ stays out)
        if p.name == '.env' or hits or p.suffix in EXCLUDE_SUFFIX or not p.exists():
            continue
        keep.append(p)
    return sorted(set(keep))


def main() -> None:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument('--group', default='TeamSpirit', help='group id for the file name')
    ap.add_argument('--pilot', action='append', default=[], help='extra pilots whose passwords must not appear')
    a = ap.parse_args()
    secrets = known_secrets(a.pilot + pilots_from_env())
    files, leaks = tracked_files(), []
    for p in files:
        try:
            text = p.read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError):
            continue
        rel = p.relative_to(ROOT).as_posix()
        leaks += [f'{rel}: known secret' for s in secrets if s in text]
        leaks += [f'{rel}: matches {h}' for h in pattern_hits(text)]
    if leaks:
        raise SystemExit('REFUSING TO BUILD - possible secrets:\n  ' + '\n  '.join(leaks))
    out = ROOT / 'dist' / f'Moltingthespace_{a.group}.zip'
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, f'Moltingthespace/{p.relative_to(ROOT).as_posix()}')
    print(f'[PASS] {len(files)} files, secret scan clean ({len(secrets)} known secret(s) + patterns) -> {out}')


if __name__ == '__main__':
    main()
