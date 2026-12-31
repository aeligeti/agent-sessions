#!/usr/bin/env python3
"""Grok search and delete behavior. Uses a throwaway GROK_HOME, never ~/.grok."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ["GROK_HOME"] = tempfile.mkdtemp(prefix="agent-sessions-grok-test-")
import server  # noqa: E402

SID = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ASK = "asked-about-widgets"
TOKEN = "token-search-9f3c2a"
HOME = Path(os.environ["GROK_HOME"])

SCHEMA = """
CREATE TABLE session_docs (
    session_id TEXT PRIMARY KEY,
    cwd TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    last_indexed_offset INTEGER NOT NULL DEFAULT 0
);
CREATE VIRTUAL TABLE session_docs_fts USING fts5(
    title, content, content='session_docs', content_rowid='rowid'
);
CREATE TRIGGER session_docs_ai AFTER INSERT ON session_docs BEGIN
    INSERT INTO session_docs_fts(rowid, title, content)
    VALUES (new.rowid, new.title, new.content);
END;
CREATE TRIGGER session_docs_ad AFTER DELETE ON session_docs BEGIN
    INSERT INTO session_docs_fts(session_docs_fts, rowid, title, content)
    VALUES ('delete', old.rowid, old.title, old.content);
END;
CREATE TRIGGER session_docs_au AFTER UPDATE ON session_docs BEGIN
    INSERT INTO session_docs_fts(session_docs_fts, rowid, title, content)
    VALUES ('delete', old.rowid, old.title, old.content);
    INSERT INTO session_docs_fts(rowid, title, content)
    VALUES (new.rowid, new.title, new.content);
END;
"""


class GrokSearchDeleteTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(HOME, ignore_errors=True)
        shutil.rmtree(Path("/tmp/sessions") / SID, ignore_errors=True)

    def setUp(self) -> None:
        shutil.rmtree(HOME, ignore_errors=True)
        HOME.mkdir()
        server._SEARCH_STATE.update(stamp=None, texts={}, peer_rev="", peer_stamp="", peer_texts={}, peer_fail_until=0.0)
        server._USER_ASK_CACHE.clear()
        self.session = HOME / "sessions" / "work" / SID
        self.session.mkdir(parents=True)
        summary = {
            "info": {"id": SID, "cwd": "/tmp/work"},
            "session_summary": "",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-02T00:00:00Z",
            "num_messages": 4,
        }
        (self.session / "summary.json").write_text(json.dumps(summary))
        user = json.dumps({
            "params": {"update": {
                "sessionUpdate": "user_message_chunk",
                "content": {"text": ASK, "_meta": {"promptIndex": 3}},
            }},
        })
        pad = b"x" * 520_000 + b"\n"
        (self.session / "updates.jsonl").write_bytes(user.encode() + b"\n" + pad)
        history = HOME / "sessions" / "work" / "prompt_history.jsonl"
        history.write_text(
            json.dumps({"session_id": SID, "prompt": "drop-me", "timestamp": 1}) + "\n"
            + json.dumps({"session_id": OTHER, "prompt": "keep-me", "timestamp": 2}) + "\n"
            + "not-json\n"
        )
        memory = HOME / "memory-v2" / "inbox"
        memory.mkdir(parents=True)
        (memory / f"{SID}__note.md").write_text("session note\n")
        (memory / f"{OTHER}__keep.md").write_text("other note\n")
        (memory / f"{SID}.md").write_text("not a leftover\n")
        logs = HOME / "logs"
        logs.mkdir()
        (logs / "unified.jsonl").write_text("keep-the-live-log\n")
        db = HOME / "sessions" / "session_search.sqlite"
        con = sqlite3.connect(db)
        con.executescript(SCHEMA)
        con.execute(
            "INSERT INTO session_docs (session_id, cwd, updated_at, title, content, content_hash) VALUES (?, ?, ?, ?, ?, ?)",
            (SID, "/tmp/work", 1, "", f"chat body {TOKEN}", "hash"),
        )
        con.commit()
        con.close()
        tmp = Path("/tmp/sessions") / SID
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        self.fake = HOME / "bin" / "grok"
        self.fake.parent.mkdir()
        self.fake.write_text("#!/bin/sh\nif [ -f \"$0.fail\" ]; then echo refused >&2; exit 1; fi\nexit 0\n")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IEXEC)

    def tearDown(self) -> None:
        shutil.rmtree(Path("/tmp/sessions") / SID, ignore_errors=True)

    def test_untitled_session_is_listed_and_searchable(self) -> None:
        _open, recent = server.collect_grok()
        self.assertEqual([row["id"] for row in recent], [SID])
        self.assertEqual(recent[0]["you_asked"], ASK)
        self.assertEqual(recent[0]["title"], "")
        for row in recent:
            row["host"] = server.THIS_HOST
        by_chat = server.filter_and_paginate({"open": [], "recent": recent}, q=TOKEN)
        by_ask = server.filter_and_paginate({"open": [], "recent": recent}, q=ASK)
        self.assertEqual([row["id"] for row in by_chat["recent"]], [SID])
        self.assertEqual([row["id"] for row in by_ask["recent"]], [SID])

    def test_dead_open_row_can_be_selected(self) -> None:
        snapshot = {
            "open": [
                {"cli": "grok", "id": SID, "host": "desktop", "alive": False},
                {"cli": "grok", "id": OTHER, "host": "desktop", "alive": True},
            ],
            "recent": [],
        }
        found = server.deletable_index(snapshot)
        self.assertIn(("grok", SID, "desktop"), found)
        self.assertNotIn(("grok", OTHER, "desktop"), found)

    def test_failed_cli_delete_leaves_the_session(self) -> None:
        self.fake.with_name("grok.fail").write_text("1")
        with mock.patch.object(server, "grok_bin", return_value=str(self.fake)):
            with self.assertRaises(ValueError):
                server.delete_session(SID)
        self.assertTrue(self.session.is_dir())
        con = sqlite3.connect(HOME / "sessions" / "session_search.sqlite")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM session_docs").fetchone()[0], 1)
        con.close()
        self.assertIn(SID, (HOME / "sessions" / "work" / "prompt_history.jsonl").read_text())
        self.assertTrue((HOME / "memory-v2" / "inbox" / f"{SID}__note.md").is_file())

    def test_successful_delete_clears_leftovers_only(self) -> None:
        with mock.patch.object(server, "grok_bin", return_value=str(self.fake)):
            server.delete_session(SID)
        self.assertFalse(self.session.exists())
        con = sqlite3.connect(HOME / "sessions" / "session_search.sqlite")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM session_docs").fetchone()[0], 0)
        con.close()
        history = (HOME / "sessions" / "work" / "prompt_history.jsonl").read_text()
        self.assertNotIn(SID, history)
        self.assertIn(OTHER, history)
        self.assertIn("not-json", history)
        inbox = HOME / "memory-v2" / "inbox"
        self.assertFalse((inbox / f"{SID}__note.md").exists())
        self.assertTrue((inbox / f"{OTHER}__keep.md").is_file())
        self.assertTrue((inbox / f"{SID}.md").is_file())
        self.assertEqual((HOME / "logs" / "unified.jsonl").read_text(), "keep-the-live-log\n")
        self.assertFalse((Path("/tmp/sessions") / SID).exists())

    def test_tailnet_page_may_post_and_another_site_may_not(self) -> None:
        page = "board.example"
        self.assertTrue(server.post_is_same_origin({
            "Host": f"{page}:8791",
            "Origin": f"https://{page}:8791",
        }))
        self.assertTrue(server.post_is_same_origin({"Host": "127.0.0.1:8791"}))
        self.assertTrue(server.post_is_same_origin({
            "Host": "127.0.0.1:8791",
            "Origin": "http://127.0.0.1:8791",
        }))
        self.assertFalse(server.post_is_same_origin({
            "Host": "127.0.0.1:8791",
            "Origin": "https://evil.example",
        }))
        self.assertFalse(server.post_is_same_origin({
            "Host": f"{page}:8791",
            "Origin": "https://evil.example",
        }))
        self.assertFalse(server.post_is_same_origin({"Host": f"{page}:8791"}))
        self.assertFalse(server.post_is_same_origin({
            "Host": f"{page}:8791",
            "Origin": "null",
        }))

    def test_live_session_is_not_deleted(self) -> None:
        with mock.patch.object(server, "session_is_alive", return_value=True):
            with mock.patch.object(server, "grok_bin", side_effect=AssertionError("cli was called")):
                with self.assertRaises(ValueError):
                    server.delete_session(SID)
        self.assertTrue(self.session.is_dir())


class ConsolidateConfigTest(unittest.TestCase):
    def test_rules_group_swarm_worktrees_and_keep_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"consolidate": ["/tmp/team-swarm*", "/tmp/other"]}))
            with mock.patch.dict(os.environ, {"AGENT_SESSIONS_CONFIG": str(path)}):
                payload = {
                    "open": [{
                        "cwd": "/tmp/team-swarm-wt/abc/task",
                        "resume": "cd /tmp/team-swarm-wt/abc/task && codex resume 'abc'",
                    }],
                    "recent": [
                        {"cwd": "/tmp/other/leaf", "resume": "cd /tmp/other/leaf && grok --resume 'x'"},
                        {"cwd": "/tmp/other", "resume": "grok"},
                        {"cwd": "/tmp/unmatched-proj", "resume": "cd /tmp/unmatched-proj && grok --resume 'y'", "group": "stale"},
                        {"cwd": "/tmp/team-swarm", "resume": "grok"},
                    ],
                }
                self.assertEqual(server.apply_consolidate(payload), "")
        swarm = payload["open"][0]
        self.assertEqual(swarm["group"], "/tmp/team-swarm")
        self.assertEqual(swarm["cwd"], "/tmp/team-swarm-wt/abc/task")
        self.assertIn("/tmp/team-swarm-wt/abc/task", swarm["resume"])
        self.assertEqual(payload["recent"][0]["group"], "/tmp/other")
        self.assertEqual(payload["recent"][1]["group"], "/tmp/other")
        self.assertNotIn("group", payload["recent"][2])
        self.assertEqual(payload["recent"][2]["cwd"], "/tmp/unmatched-proj")
        self.assertEqual(payload["recent"][3]["group"], "/tmp/team-swarm")

    def test_missing_file_is_a_no_op(self) -> None:
        missing = "/tmp/agent-sessions-config-missing.json"
        payload = {"open": [{"cwd": "/tmp/team-swarm-wt/a", "group": "keep"}], "recent": []}
        with mock.patch.dict(os.environ, {"AGENT_SESSIONS_CONFIG": missing}):
            self.assertEqual(server.apply_consolidate(payload), "")
        self.assertEqual(payload["open"][0]["group"], "keep")

    def test_invalid_config_reports_and_skips_grouping(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{")
            payload = {"open": [{"cwd": "/tmp/team-swarm-wt/a"}], "recent": []}
            with mock.patch.dict(os.environ, {"AGENT_SESSIONS_CONFIG": str(path)}):
                self.assertEqual(server.apply_consolidate(payload), "Config: invalid JSON")
            path.write_text(json.dumps({"consolidate": ["*"]}))
            with mock.patch.dict(os.environ, {"AGENT_SESSIONS_CONFIG": str(path)}):
                self.assertIn("absolute prefix", server.apply_consolidate(payload))
        self.assertNotIn("group", payload["open"][0])


class AgyGhostSummaryTest(unittest.TestCase):
    """Ghost conversation_summaries rows without a conversations/<id>.db file."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-sessions-agy-test-"))
        self.home = self.tmp / "agy"
        (self.home / "conversations").mkdir(parents=True)
        self.db = self.home / "conversation_summaries.db"
        con = sqlite3.connect(self.db)
        con.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                step_count INTEGER,
                last_modified_time TEXT,
                workspace_uris TEXT,
                killed INTEGER,
                nesting_depth INTEGER,
                parent_conversation_id TEXT
            )
            """
        )
        con.execute(
            """
            INSERT INTO conversation_summaries VALUES
            (?, 'Ghost Title', 'ghost preview', 3, '2026-01-01 00:00:00+00:00',
             '["file:///tmp/work"]', 0, 0, ''),
            (?, 'Real Title', 'real preview', 5, '2026-01-02 00:00:00+00:00',
             '["file:///tmp/work"]', 0, 0, '')
            """,
            (SID, OTHER),
        )
        con.commit()
        con.close()
        (self.home / "conversations" / f"{OTHER}.db").write_bytes(b"")
        self._agy_home = server.AGY_HOME
        server.AGY_HOME = self.home

    def tearDown(self) -> None:
        server.AGY_HOME = self._agy_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_collect_skips_ghost_summaries(self) -> None:
        open_rows, recent = server.collect_agy({})
        self.assertEqual(open_rows, [])
        self.assertEqual([row["id"] for row in recent], [OTHER])

    def test_not_found_delete_purges_ghost_summary(self) -> None:
        fake = self.tmp / "agy-fake"
        fake.write_text("#!/bin/sh\necho 'Error: conversation not found' >&2\nexit 1\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        with mock.patch.object(server, "agy_bin", return_value=str(fake)):
            with mock.patch.object(server, "live_sessions", return_value=({}, {})):
                server.delete_agy(SID)
        con = sqlite3.connect(self.db)
        left = {row[0] for row in con.execute("SELECT conversation_id FROM conversation_summaries")}
        con.close()
        self.assertEqual(left, {OTHER})


if __name__ == "__main__":
    unittest.main()
