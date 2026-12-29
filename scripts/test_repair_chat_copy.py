"""Synthetic tests only. No production database or backup is read."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import repair_chat_copy as tool


class RepairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.backup = Path(tmp.name) / "snapshot.zip"
        self.enterContext(patch.object(tool, "BACKUP", self.backup))
        self.archive(b"no matching IDs")
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE sessions(id TEXT PRIMARY KEY);
            CREATE TABLE turns(id TEXT PRIMARY KEY, session_id TEXT REFERENCES sessions);
            CREATE TABLE messages(id INTEGER PRIMARY KEY);
            CREATE TABLE turn_events(id INTEGER PRIMARY KEY, seq INTEGER, type TEXT,
              metadata_json TEXT, turn_id TEXT REFERENCES turns);
            CREATE TABLE turn_submissions(session_id TEXT REFERENCES sessions,
              turn_id TEXT REFERENCES turns);
            INSERT INTO turn_submissions(rowid, session_id, turn_id) VALUES (116,'session-qa','turn-qa');
            INSERT INTO sessions VALUES ('keep');
            INSERT INTO turns VALUES ('live','keep');
            INSERT INTO turn_events VALUES(8,1,'done','{}','live');
        """)
        data = {
            1: ("session", {"session_id":"session-qa", "turn_id":"turn-qa"}),
            8: ("done", {"user_message_id":229, "assistant_message_id":230}),
            9: ("session_meta", {"session_id":"session-qa"}),
        }
        for seq in range(1,10):
            kind, meta = data.get(seq, ("progress", {}))
            self.db.execute("INSERT INTO turn_events VALUES(?,?,?,?,?)",
                            (251748+seq, seq, kind, json.dumps(meta), "turn-qa"))
        self.db.commit()

    def archive(self, content):
        with ZipFile(self.backup, "w") as z:
            z.writestr("LinkTutor-backup/data/user/chat_history.db", content)

    def test_preserves_unrelated_and_archives_all(self):
        tool.repair(self.db)
        self.assertEqual(self.db.execute("SELECT id FROM turn_events").fetchall(), [(8,)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM isolated_turn_events").fetchone(), (9,))
        self.assertEqual(self.db.execute("SELECT original_rowid FROM isolated_turn_submissions").fetchone(), (116,))
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.expect_stop()

    def expect_stop(self):
        self.db.commit()
        before = tool.snapshot(self.db)
        with self.assertRaises((ValueError, sqlite3.IntegrityError)), self.db:
            tool.repair(self.db)
        self.assertEqual(tool.snapshot(self.db), before)

    def test_matching_backup_stops(self):
        self.archive(b"turn-qa")
        self.expect_stop()

    def test_unexpected_damage_stops(self):
        self.db.execute("DELETE FROM turn_events WHERE seq=8")
        self.expect_stop()

    def test_mismatched_identity_stops(self):
        self.db.execute("UPDATE turn_submissions SET session_id='different'")
        self.expect_stop()

    def test_interrupted_second_table_rolls_back_first(self):
        self.db.execute("""CREATE TRIGGER fail BEFORE DELETE ON turn_submissions
                         BEGIN SELECT RAISE(ABORT, 'injected'); END""")
        self.expect_stop()


if __name__ == "__main__":
    unittest.main()
