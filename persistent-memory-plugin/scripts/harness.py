import os
import sys
import json
import sqlite3
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

# Paths
USER_PROFILE = os.environ.get("USERPROFILE", str(Path.home()))
_DEFAULT_BRAIN_DIRS = [
    Path(USER_PROFILE) / ".gemini" / "antigravity" / "brain",
    Path(USER_PROFILE) / ".gemini" / "antigravity-ide" / "brain",
]
BRAIN_DIR = next((d for d in _DEFAULT_BRAIN_DIRS if d.exists()), _DEFAULT_BRAIN_DIRS[0])
_INITIAL_BRAIN_DIR = BRAIN_DIR
DB_PATH = Path(
    os.environ.get("PERSISTENT_MEMORY_DB_PATH") or (Path(__file__).resolve().parent.parent / "memory.db")
)

STOPWORDS = {
    "the", "a", "an", "is", "are", "to", "for", "and", "or", "in", "on", "of",
    "with", "this", "that", "it", "can", "you", "fix", "make", "do", "how",
    "what", "where", "why", "please", "just", "now", "then",
    "all", "any", "but", "did", "get", "had", "has", "her", "his", "its",
    "let", "may", "new", "not", "old", "one", "our", "out", "put", "say",
    "see", "she", "too", "two", "use", "was", "way", "who", "from", "have",
    "been", "were", "will", "into", "more", "some", "than", "them", "very",
    "when", "your", "also", "about",
}


def _configure_utf8_stdio():
    """Ensure stdout/stderr use UTF-8 with replacement on legacy console codepages."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def get_brain_dirs():
    """Return deduplicated candidate Antigravity brain directories."""
    env_override = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if env_override:
        raw_dirs = [Path(p.strip()).expanduser() for p in env_override.split(os.pathsep) if p.strip()]
    elif BRAIN_DIR != _INITIAL_BRAIN_DIR:
        raw_dirs = [Path(BRAIN_DIR)]
    else:
        raw_dirs = list(_DEFAULT_BRAIN_DIRS)

    seen = set()
    result = []
    for d in raw_dirs:
        key = str(d)
        if key not in seen:
            seen.add(key)
            result.append(d)
    return result


def open_db(db_path=None):
    """Open SQLite connection configured with WAL mode and a 5s busy timeout."""
    target = Path(db_path) if db_path is not None else DB_PATH
    conn = sqlite3.connect(target, timeout=5.0)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def extract_keywords(text):
    """Tokenize free text into cleaned search keywords, preserving hyphen/underscore
    compounds, short technical identifiers, and CJK phrases."""
    raw = text or ""
    tokens = re.findall(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", raw.lower())
    keywords = []
    for token in tokens:
        parts = [p for p in re.split(r"[-_]", token) if p]
        if not parts or all(p in STOPWORDS for p in parts):
            continue
        is_compound = "-" in token or "_" in token
        has_digit = any(ch.isdigit() for ch in token)
        if (is_compound and any(len(p) >= 2 for p in parts)) or (has_digit and len(token) >= 2) or len(token) >= 3:
            keywords.append(token)

    cjk_tokens = re.findall(r"[\u4e00-\u9fff]{2,}", raw)
    return list(dict.fromkeys(keywords + cjk_tokens))


def extract_cjk_terms(keywords):
    """Return keywords that contain CJK characters for LIKE-based fallback."""
    return [kw for kw in keywords if re.search(r"[\u4e00-\u9fff]", kw)]


def build_safe_fts_query(text, max_terms=30):
    """Convert free text into an FTS5-safe quoted-token OR query."""
    keywords = extract_keywords(text)
    if not keywords:
        return None
    escaped = [f'"{kw.replace(chr(34), chr(34) * 2)}"' for kw in keywords[:max_terms]]
    return " OR ".join(escaped)


def init_db(silent=False, db_path=None):
    target = Path(db_path) if db_path is not None else DB_PATH
    if not silent:
        print(f"Initializing database at {target.absolute()}...")
    conn = open_db(target)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            workspace TEXT,
            last_updated TEXT
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT,
            role TEXT,
            content TEXT,
            timestamp TEXT,
            FOREIGN KEY (conversation_id) REFERENCES conversations (id)
        )
    ''')
    c.execute('''
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            conversation_id UNINDEXED,
            role UNINDEXED,
            content,
            timestamp UNINDEXED,
            content='messages',
            content_rowid='id'
        )
    ''')
    c.execute('''
        CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, conversation_id, role, content, timestamp)
            VALUES (new.id, new.conversation_id, new.role, new.content, new.timestamp);
        END;
    ''')
    c.execute('''
        CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, conversation_id, role, content, timestamp)
            VALUES ('delete', old.id, old.conversation_id, old.role, old.content, old.timestamp);
        END;
    ''')
    c.execute('''
        CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, conversation_id, role, content, timestamp)
            VALUES ('delete', old.id, old.conversation_id, old.role, old.content, old.timestamp);
            INSERT INTO messages_fts(rowid, conversation_id, role, content, timestamp)
            VALUES (new.id, new.conversation_id, new.role, new.content, new.timestamp);
        END;
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS user_profile (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule TEXT UNIQUE,
            source_conversation TEXT,
            timestamp TEXT
        )
    ''')
    conn.commit()
    return conn


def _clean_extracted_path(raw_path):
    cleaned = (raw_path or "").strip().strip("`\"'")
    return cleaned.rstrip(".,;") if cleaned else None


def extract_workspace(content):
    """Attempt to extract a Windows or POSIX workspace path from system context."""
    if not content or not isinstance(content, str):
        return None

    path_prefix = r'(?:[A-Za-z]:\\|/(?!/))'

    # Active Workspaces bullet list:
    # Active Workspaces:
    # - /path/to/workspace
    match = re.search(rf'Active Workspaces:\s*\r?\n\s*-\s*({path_prefix}[^\r\n]+)', content)
    if match:
        return _clean_extracted_path(match.group(1))

    # Command Working Directory header
    match = re.search(rf'Command Working Directory:\s*({path_prefix}[^\r\n]+)', content)
    if match:
        return _clean_extracted_path(match.group(1))

    # Mapping line like: /path/to/workspace -> CorpusName
    match = re.search(rf'({path_prefix}[^\r\n]+?)\s+->\s+', content)
    if match:
        return _clean_extracted_path(match.group(1))

    # CWD from terminal actions
    match = re.search(rf'CWD:\s*({path_prefix}[^\r\n]+)', content)
    if match:
        return _clean_extracted_path(match.group(1))

    # Active Document
    match = re.search(rf'Active Document:\s*({path_prefix}[^\r\n]+?)\s*\(', content)
    if match:
        filepath = _clean_extracted_path(match.group(1))
        if not filepath:
            return None
        if re.match(r'^[A-Za-z]:\\', filepath):
            return str(PureWindowsPath(filepath).parent)
        return str(PurePosixPath(filepath).parent)

    return None


def _find_transcript_file(conv_dir):
    logs_dir = conv_dir / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = logs_dir / name
        if candidate.exists():
            return candidate
    return None


def process_transcripts(conn, brain_dirs=None):
    c = conn.cursor()
    candidate_dirs = [Path(d) for d in (brain_dirs if brain_dirs is not None else get_brain_dirs())]
    existing_dirs = [d for d in candidate_dirs if d.exists()]

    if not existing_dirs:
        checked = ", ".join(str(d) for d in candidate_dirs)
        print(f"Error: No brain directory found (checked: {checked})")
        return 0

    processed_count = 0
    seen_convs = set()

    for brain_dir in existing_dirs:
        print(f"Scanning for conversations in {brain_dir}...")

        for conv_dir in brain_dir.iterdir():
            if not conv_dir.is_dir():
                continue

            conv_id = conv_dir.name
            if conv_id in seen_convs:
                continue

            log_file = _find_transcript_file(conv_dir)
            if not log_file:
                continue

            seen_convs.add(conv_id)
            print(f"Processing conversation: {conv_id}")

            workspace = "Unknown Project"
            messages_to_insert = []
            last_updated = ""

            try:
                with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        try:
                            step = json.loads(line)
                            step_type = step.get("type")
                            source = step.get("source")
                            content = step.get("content")
                            if not isinstance(content, str):
                                content = ""
                            created_at = step.get("created_at", "")

                            if created_at:
                                last_updated = created_at

                            if workspace == "Unknown Project" and content:
                                extracted = extract_workspace(content)
                                if extracted:
                                    workspace = extracted

                            if step_type == "USER_INPUT":
                                clean_content = re.sub(
                                    r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>.*",
                                    r"\1",
                                    content,
                                    flags=re.DOTALL,
                                ).strip()
                                if clean_content:
                                    messages_to_insert.append((conv_id, "USER", clean_content, created_at))
                            elif step_type == "PLANNER_RESPONSE" or source == "MODEL":
                                if content.strip():
                                    messages_to_insert.append((conv_id, "AI", content.strip(), created_at))
                        except json.JSONDecodeError:
                            continue
            except Exception as e:
                print(f"Failed to read {log_file}: {e}")
                continue

            c.execute(
                "INSERT OR REPLACE INTO conversations (id, workspace, last_updated) VALUES (?, ?, ?)",
                (conv_id, workspace, last_updated),
            )
            c.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))
            if messages_to_insert:
                c.executemany(
                    "INSERT INTO messages (conversation_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                    messages_to_insert,
                )
            processed_count += 1

    try:
        c.execute("INSERT INTO messages_fts(messages_fts) VALUES('optimize')")
    except sqlite3.Error:
        pass

    conn.commit()
    print(f"Database updated successfully! ({processed_count} conversations processed)")
    return processed_count


def search_memory(conn, query):
    c = conn.cursor()
    print(f"\n--- Searching for: '{query}' ---\n")

    fts_query = build_safe_fts_query(query)
    if not fts_query:
        print("No searchable keywords in query.")
        return []

    c.execute(
        '''
        SELECT c.workspace, f.role, snippet(messages_fts, 2, '>', '<', '...', 64), f.timestamp, bm25(messages_fts) as rank
        FROM messages_fts f
        JOIN conversations c ON f.conversation_id = c.id
        WHERE messages_fts MATCH ?
        ORDER BY rank
        LIMIT 10
        ''',
        (fts_query,),
    )
    results = c.fetchall()

    if not results:
        cjk_terms = extract_cjk_terms(extract_keywords(query))
        if cjk_terms:
            like_clauses = " OR ".join("m.content LIKE ?" for _ in cjk_terms[:5])
            params = [f"%{term}%" for term in cjk_terms[:5]]
            c.execute(
                f'''
                SELECT c.workspace, m.role, m.content, m.timestamp, 0.0 as rank
                FROM messages m
                JOIN conversations c ON m.conversation_id = c.id
                WHERE ({like_clauses})
                ORDER BY m.id DESC
                LIMIT 10
                ''',
                params,
            )
            results = c.fetchall()

    if not results:
        print("No results found.")
        return []

    for workspace, role, content, timestamp, rank in results:
        print(f"[{timestamp}] Project: {workspace} | {role} (Rank: {rank:.2f}):")
        preview = content[:200] + "..." if len(content) > 200 else content
        print(f"{preview}\n{'-' * 40}")

    return results


def check_status(db_path=None, brain_dirs=None, silent=False):
    """Inspect brain directories, transcript discovery, and memory.db health without mutating state."""
    candidate_dirs = [Path(d) for d in (brain_dirs if brain_dirs is not None else get_brain_dirs())]
    found_dirs = [d for d in candidate_dirs if d.exists()]

    seen_convs = set()
    for d in found_dirs:
        try:
            for conv_dir in d.iterdir():
                if not conv_dir.is_dir() or conv_dir.name in seen_convs:
                    continue
                if _find_transcript_file(conv_dir):
                    seen_convs.add(conv_dir.name)
        except OSError:
            continue

    target_db = Path(db_path) if db_path is not None else DB_PATH
    db_exists = target_db.exists()
    db_size_bytes = target_db.stat().st_size if db_exists else 0

    tables_ok = False
    fts_ok = False
    conversations = 0
    messages = 0
    rules = 0
    last_updated = None
    db_error = None

    if db_exists:
        conn = None
        try:
            conn = open_db(target_db)
            c = conn.cursor()
            c.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
            names = {row[0] for row in c.fetchall()}
            required = {"conversations", "messages", "messages_fts", "user_profile"}
            tables_ok = required.issubset(names)
            if tables_ok:
                c.execute("SELECT COUNT(*), MAX(last_updated) FROM conversations")
                row = c.fetchone()
                conversations = row[0] or 0
                last_updated = row[1]
                c.execute("SELECT COUNT(*) FROM messages")
                messages = c.fetchone()[0] or 0
                c.execute("SELECT COUNT(*) FROM user_profile")
                rules = c.fetchone()[0] or 0
                c.execute("SELECT COUNT(*) FROM messages_fts")
                _ = c.fetchone()
                fts_ok = True
        except sqlite3.Error as exc:
            db_error = str(exc)
        finally:
            if conn is not None:
                conn.close()

    hints = []
    if not found_dirs:
        hints.append(
            "No Antigravity brain directory found. Set ANTIGRAVITY_BRAIN_DIR if transcripts live in a custom location."
        )
    if not db_exists:
        hints.append("memory.db does not exist yet. Run 'python ./scripts/harness.py update' to initialize and index transcripts.")
    elif db_error or not tables_ok or not fts_ok:
        hints.append("memory.db schema/FTS5 check failed. Run 'python ./scripts/harness.py update' to repair or re-index.")
    elif messages == 0 and len(seen_convs) > 0:
        hints.append("Transcripts were found on disk, but 0 messages are indexed. Run 'python ./scripts/harness.py update'.")

    ok = (db_exists and tables_ok and fts_ok and db_error is None) or (not db_exists and len(found_dirs) > 0)
    status = {
        "brain_dirs_checked": [str(d) for d in candidate_dirs],
        "brain_dirs_found": [str(d) for d in found_dirs],
        "transcript_count": len(seen_convs),
        "db_path": str(target_db.absolute()),
        "db_exists": db_exists,
        "db_size_bytes": db_size_bytes,
        "tables_ok": tables_ok,
        "fts_ok": fts_ok,
        "conversations": conversations,
        "messages": messages,
        "rules": rules,
        "last_updated": last_updated,
        "db_error": db_error,
        "ok": ok,
        "hints": hints,
    }

    if not silent:
        print("=== Persistent Memory Status ===")
        print(f"Brain dirs checked : {', '.join(status['brain_dirs_checked'])}")
        print(f"Brain dirs found   : {', '.join(status['brain_dirs_found']) or 'None'}")
        print(f"Transcripts found  : {status['transcript_count']}")
        print(f"Database path      : {status['db_path']}")
        if db_exists:
            print(f"Database size      : {db_size_bytes} bytes")
            print(f"Schema / FTS5 OK   : {tables_ok and fts_ok}")
            print(f"Indexed counts     : {conversations} conversations, {messages} messages, {rules} rules")
            print(f"Last updated       : {last_updated or 'N/A'}")
            if db_error:
                print(f"Database error     : {db_error}")
        else:
            print("Database status    : Not initialized yet")
        if hints:
            print("Next steps:")
            for hint in hints:
                print(f"  - {hint}")
        else:
            print("Status             : Operational")

    return status


if __name__ == "__main__":
    import argparse

    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Persistent Memory Harness")
    parser.add_argument("action", choices=["update", "search", "status"], help="Action to perform")
    parser.add_argument("query", nargs="?", help="Search query (required for search action)")

    args = parser.parse_args()

    if args.action == "status":
        result = check_status()
        if result["db_exists"] and (not result["tables_ok"] or not result["fts_ok"] or result["db_error"]):
            sys.exit(1)
        sys.exit(0)

    conn = init_db()
    try:
        if args.action == "update":
            process_transcripts(conn)
        elif args.action == "search":
            if not args.query:
                print("Error: Please provide a search query.")
            else:
                search_memory(conn, args.query)
    finally:
        conn.close()
