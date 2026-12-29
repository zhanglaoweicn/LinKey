"""Case-specific LinKey chat repair. Only outputs a NEW private offline copy.

Run on Windows with Python 3.14+. Never point the application at the evidence
folder. No credentials, messages or student IDs are printed.
"""
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data-home/data/user/chat_history.db"
BACKUP = ROOT / "data-home/backups/LinkTutor-backup-20261120-225006.zip"


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    if not path.exists():
        return None
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(db):
    result = {}
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        quoted = '"' + name.replace('"', '""') + '"'
        result[name] = Counter(
            hashlib.sha256(repr(tuple(row)).encode()).digest()
            for row in db.execute("SELECT * FROM " + quoted)
        )
    return result


def verify(db):
    check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity")


def repair(db):
    """Only for the known offline snapshot. No reconstruction from inferred text."""
    verify(db)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE")
    original = snapshot(db)
    errors = db.execute("PRAGMA foreign_key_check").fetchall()
    expected = {("turn_events", n, "turns") for n in range(251749, 251758)}
    expected.update({("turn_submissions", 116, p) for p in ("turns", "sessions")})
    check(len(errors) == 11 and {e[:3] for e in errors} == expected, "unexpected damage")
    sid, tid = db.execute(
        "SELECT session_id,turn_id FROM turn_submissions WHERE rowid=116"
    ).fetchone()
    events = db.execute(
        "SELECT id,seq,type,metadata_json FROM turn_events WHERE turn_id=? ORDER BY seq",
        (tid,),
    ).fetchall()
    check([(r[0], r[1]) for r in events] == [(251748+i, i) for i in range(1, 10)], "sequence")
    meta = {r[2]: json.loads(r[3] or "{}") for r in events}
    check(meta["session"] == {"session_id": sid, "turn_id": tid}, "identity")
    check(meta["session_meta"]["session_id"] == sid, "title association")
    check((meta["done"]["user_message_id"], meta["done"]["assistant_message_id"])
          == (229, 230), "message IDs")
    check(not db.execute("SELECT 1 FROM messages WHERE id IN (229,230)").fetchone(), "message conflict")
    with zipfile.ZipFile(BACKUP) as archive:
        data = archive.read("LinkTutor-backup/data/user/chat_history.db")
        check(sid.encode() not in data and tid.encode() not in data, "review possible recovery")
    # Quarantine inside this offline copy only. Never synthesize missing parents
    # or silently expose possibly deleted conversations to an active profile.
    for table, condition, count in (
        ("turn_events", "id BETWEEN 251749 AND 251757", 9),
        ("turn_submissions", "rowid=116", 1),
    ):
        db.execute(f"CREATE TABLE isolated_{table} AS SELECT rowid AS original_rowid,* "
                   f"FROM {table} WHERE {condition}")
        check(db.execute(f"DELETE FROM {table} WHERE {condition}").rowcount == count, "row count")
    current = snapshot(db)
    for table in ("turn_events", "turn_submissions"):
        archived = current.pop("isolated_" + table)
        check(archived, "missing archive")
        for row in db.execute(f"SELECT * FROM isolated_{table}"):
            current[table][hashlib.sha256(repr(row[1:]).encode()).digest()] += 1
    check(current == original, "unexpected row changes")
    check(not db.execute("PRAGMA foreign_key_check").fetchall(), "foreign keys")
    verify(db)
    db.commit()


def main():
    check(sys.version_info >= (3, 14), "Python 3.14+ required for private Windows directory")
    sources = [Path(str(SOURCE) + ext) for ext in ("", "-wal", "-journal")] + [BACKUP]
    before = {p: sha(p) for p in sources}
    check(before[SOURCE] and before[BACKUP], "missing input")
    out = ROOT / "work/chat-repair-private"
    out.mkdir(mode=0o700, exist_ok=False)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        for src in sources[:-1]:
            if before[src]:
                dst = Path(tmp) / src.name
                shutil.copyfile(src, dst)
                check(sha(dst) == before[src], "input changed")
        path = Path(tmp) / SOURCE.name
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            repair(db)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            verify(db)
            check(not db.execute("PRAGMA foreign_key_check").fetchall(), "reopen")
        check(all(sha(p) == h for p, h in before.items()), "source changed during repair")
        path.rename(out / "chat-repaired-offline.db")
    print("PASS: 11 -> 0 FK violations, 10 rows isolated, all original values accounted for")
    print("PASS: original database and backup hashes unchanged")


if __name__ == "__main__":
    main()
