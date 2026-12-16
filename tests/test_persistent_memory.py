import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "persistent-memory-plugin" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import harness
import proactive_memory
import consolidate


def _load_mcp_server():
    if "mcp" not in sys.modules:
        mcp_mod = types.ModuleType("mcp")
        mcp_server_mod = types.ModuleType("mcp.server")
        fastmcp_mod = types.ModuleType("mcp.server.fastmcp")

        class _StubFastMCP:
            def __init__(self, name):
                self.name = name

            def tool(self):
                def _decorator(fn):
                    return fn
                return _decorator

            def run(self, transport="stdio"):
                return None

        fastmcp_mod.FastMCP = _StubFastMCP
        mcp_server_mod.fastmcp = fastmcp_mod
        mcp_mod.server = mcp_server_mod
        sys.modules["mcp"] = mcp_mod
        sys.modules["mcp.server"] = mcp_server_mod
        sys.modules["mcp.server.fastmcp"] = fastmcp_mod

    import mcp_memory_server
    return mcp_memory_server


mcp_memory_server = _load_mcp_server()


class PersistentMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "memory.db"
        self.brain_primary = self.root / "antigravity" / "brain"
        self.brain_legacy = self.root / "antigravity-ide" / "brain"
        self.brain_primary.mkdir(parents=True)
        self.brain_legacy.mkdir(parents=True)

        self._orig_harness_db = harness.DB_PATH
        self._orig_proactive_db = proactive_memory.DB_PATH
        self._orig_mcp_db = mcp_memory_server.DB_PATH
        self._orig_consolidate_db = consolidate.DB_PATH

        harness.DB_PATH = self.db_path
        proactive_memory.DB_PATH = self.db_path
        mcp_memory_server.DB_PATH = self.db_path
        consolidate.DB_PATH = self.db_path

    def tearDown(self):
        harness.DB_PATH = self._orig_harness_db
        proactive_memory.DB_PATH = self._orig_proactive_db
        mcp_memory_server.DB_PATH = self._orig_mcp_db
        consolidate.DB_PATH = self._orig_consolidate_db
        self.tmp.cleanup()

    def _write_transcript(self, brain_dir, conv_id, lines, filename="transcript_full.jsonl"):
        log_dir = brain_dir / conv_id / ".system_generated" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / filename
        with open(log_file, "w", encoding="utf-8") as f:
            for item in lines:
                if isinstance(item, str):
                    f.write(item + "\n")
                else:
                    f.write(json.dumps(item, ensure_ascii=False) + "\n")
        return log_file

    def test_extract_keywords_and_safe_fts_query(self):
        kws = harness.extract_keywords('Fix docker-compose L3 MCP error with "ELECTRON_RUN_AS_NODE" and 中文記憶')
        self.assertIn("docker-compose", kws)
        self.assertIn("l3", kws)
        self.assertIn("mcp", kws)
        self.assertIn("electron_run_as_node", kws)
        self.assertIn("中文記憶", kws)

        fts = harness.build_safe_fts_query('docker-compose "quoted" --invalid:')
        self.assertIsNotNone(fts)
        self.assertIn('"docker-compose"', fts)
        self.assertIn('"quoted"', fts)
        self.assertIsNone(harness.build_safe_fts_query("the and or ? !"))

    def test_extract_workspace_cross_platform(self):
        win_ctx = "C:\\Users\\dev\\repo -> Corpus\n"
        self.assertEqual(harness.extract_workspace(win_ctx), "C:\\Users\\dev\\repo")

        posix_map = "/home/dev/my-app -> Corpus\n"
        self.assertEqual(harness.extract_workspace(posix_map), "/home/dev/my-app")

        active_ws = "Active Workspaces:\n- /Users/dev/workspace-a\n"
        self.assertEqual(harness.extract_workspace(active_ws), "/Users/dev/workspace-a")

        cmd_cwd = "Command Working Directory: /opt/services/api\n"
        self.assertEqual(harness.extract_workspace(cmd_cwd), "/opt/services/api")

        posix_doc = "Active Document: /home/dev/app/src/main.py (python)\n"
        self.assertEqual(harness.extract_workspace(posix_doc), "/home/dev/app/src")

        win_doc = "Active Document: D:\\work\\proj\\index.ts (typescript)\n"
        self.assertEqual(harness.extract_workspace(win_doc), "D:\\work\\proj")

    def test_process_transcripts_and_search_safety(self):
        self._write_transcript(
            self.brain_primary,
            "conv-1",
            [
                {
                    "type": "USER_INPUT",
                    "content": "Active Workspaces:\n- /home/dev/repo-one\n<USER_REQUEST>\nFix docker-compose crash and 中文記憶搜尋\n</USER_REQUEST>",
                    "created_at": "2026-12-10T10:00:00Z",
                },
                "{bad json line",
                {
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "content": "Resolved docker-compose issue by updating L3 network bridge and 中文記憶搜尋.",
                    "created_at": "2026-12-10T10:01:00Z",
                },
                {"type": "PLANNER_RESPONSE", "content": None, "created_at": "2026-12-10T10:02:00Z"},
            ],
        )
        # Duplicate conv-1 in legacy dir should be skipped; conv-2 in legacy dir should be indexed
        self._write_transcript(
            self.brain_legacy,
            "conv-1",
            [{"type": "USER_INPUT", "content": "duplicate should be ignored", "created_at": "2026-12-10T09:00:00Z"}],
        )
        self._write_transcript(
            self.brain_legacy,
            "conv-2",
            [
                {
                    "type": "USER_INPUT",
                    "content": "CWD: C:\\work\\app\n<USER_REQUEST>\nAlways use UTF-8 encoding.\n</USER_REQUEST>",
                    "created_at": "2026-12-11T10:00:00Z",
                },
            ],
            filename="transcript.jsonl",
        )

        conn = harness.init_db(silent=True, db_path=self.db_path)
        try:
            count = harness.process_transcripts(conn, brain_dirs=[self.brain_primary, self.brain_legacy])
            self.assertEqual(count, 2)

            # Hyphenated / punctuated query must not raise sqlite3.OperationalError
            res_hyphen = harness.search_memory(conn, "docker-compose --fix?")
            self.assertTrue(len(res_hyphen) >= 1)

            # CJK fallback search
            res_cjk = harness.search_memory(conn, "中文記憶搜尋")
            self.assertTrue(len(res_cjk) >= 1)
        finally:
            conn.close()

    def test_check_status_non_mutating_and_cli(self):
        # Must not create memory.db before update
        status_before = harness.check_status(
            db_path=self.db_path,
            brain_dirs=[self.brain_primary],
            silent=True,
        )
        self.assertFalse(self.db_path.exists())
        self.assertFalse(status_before["db_exists"])
        self.assertTrue(len(status_before["hints"]) >= 1)

        self._write_transcript(
            self.brain_primary,
            "conv-status",
            [{"type": "USER_INPUT", "content": "<USER_REQUEST>status check test</USER_REQUEST>", "created_at": "2026-12-12T00:00:00Z"}],
        )
        conn = harness.init_db(silent=True, db_path=self.db_path)
        try:
            harness.process_transcripts(conn, brain_dirs=[self.brain_primary])
        finally:
            conn.close()

        status_after = harness.check_status(
            db_path=self.db_path,
            brain_dirs=[self.brain_primary],
            silent=True,
        )
        self.assertTrue(status_after["db_exists"])
        self.assertTrue(status_after["tables_ok"])
        self.assertTrue(status_after["fts_ok"])
        self.assertEqual(status_after["conversations"], 1)
        self.assertEqual(status_after["messages"], 1)
        self.assertEqual(status_after["transcript_count"], 1)
        self.assertTrue(status_after["ok"])

        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "harness.py"), "status"],
            env={
                **os.environ,
                "ANTIGRAVITY_BRAIN_DIR": str(self.brain_primary),
                "PERSISTENT_MEMORY_DB_PATH": str(self.db_path),
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Persistent Memory Status", proc.stdout)
        self.assertIn("1 conversations, 1 messages", proc.stdout)

    def test_proactive_memory_exclusion_payload_and_cjk(self):
        self._write_transcript(
            self.brain_primary,
            "conv-past",
            [
                {
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>Past docker-compose fix and 中文設定</USER_REQUEST>",
                    "created_at": "2026-12-09T10:00:00Z",
                }
            ],
        )
        current_log = self._write_transcript(
            self.brain_primary,
            "conv-current",
            [
                {
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>Need docker-compose help and 中文設定</USER_REQUEST>",
                    "created_at": "2026-12-10T10:00:00Z",
                }
            ],
        )

        conn = harness.init_db(silent=True, db_path=self.db_path)
        try:
            harness.process_transcripts(conn, brain_dirs=[self.brain_primary])
        finally:
            conn.close()

        payload = {"common": {"transcript_path": str(current_log)}}
        tpath = proactive_memory.extract_transcript_path(payload)
        self.assertEqual(tpath, str(current_log))
        self.assertEqual(proactive_memory.derive_conv_id(payload, tpath), "conv-current")

        kws = harness.extract_keywords("docker-compose")
        fts = harness.build_safe_fts_query("docker-compose")
        injected = proactive_memory.search_memory(fts, kws, exclude_conv_id="conv-current", db_path=self.db_path)
        self.assertIsNotNone(injected)
        self.assertIn("Past docker-compose fix", injected)
        self.assertNotIn("Need docker-compose help", injected)

        # CLI stdin/stdout JSON contract
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "proactive_memory.py")],
            input=json.dumps({"transcriptPath": str(current_log)}),
            env={**os.environ, "PERSISTENT_MEMORY_DB_PATH": str(self.db_path)},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn("injectSteps", data)

    def test_consolidate_and_mcp_server(self):
        self.assertEqual(consolidate.extract_rules(None), [])
        rules = consolidate.extract_rules("Rule: keep tests isolated.\nNever use bare except.")
        self.assertEqual(len(rules), 2)

        self._write_transcript(
            self.brain_primary,
            "conv-rules",
            [
                {
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>Always use parameterized SQL queries.\n中文查詢測試</USER_REQUEST>",
                    "created_at": "2026-12-12T10:00:00Z",
                }
            ],
        )
        conn = harness.init_db(silent=True, db_path=self.db_path)
        try:
            harness.process_transcripts(conn, brain_dirs=[self.brain_primary])
        finally:
            conn.close()

        inserted = consolidate.run_consolidation(db_path=self.db_path)
        self.assertEqual(inserted, 1)
        profile_out = mcp_memory_server.get_user_profile()
        self.assertIn("Always use parameterized SQL queries.", profile_out)

        search_out = mcp_memory_server.search_past_memory("中文查詢測試", limit=5)
        self.assertIn("中文查詢測試", search_out)


if __name__ == "__main__":
    unittest.main()
