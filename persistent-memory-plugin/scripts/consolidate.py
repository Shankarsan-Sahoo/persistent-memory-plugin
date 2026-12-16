import os
import sys
import re
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from harness import open_db

DB_PATH = Path(
    os.environ.get("PERSISTENT_MEMORY_DB_PATH") or (Path(__file__).resolve().parent.parent / "memory.db")
)


def extract_rules(text):
    if not text or not isinstance(text, str):
        return []
    rules = []
    # Heuristic patterns to catch user instructions/preferences
    patterns = [
        r'(?i)\b(?:always|never)\s+(?:do|use|make|write)\b.+',
        r'(?i)^rule:\s*.+',
        r'(?i)\bremember that\b.+',
        r'(?i)\bmy\s+(?:preference|prefer)\s+is\b.+'
    ]
    for p in patterns:
        matches = re.findall(p, text, flags=re.MULTILINE)
        for m in matches:
            rules.append(m.strip())
    return rules


def run_consolidation(db_path=None):
    target_db = Path(db_path) if db_path is not None else DB_PATH
    if not target_db.exists():
        return 0

    conn = open_db(target_db)
    try:
        c = conn.cursor()
        c.execute("SELECT id, conversation_id, content, timestamp FROM messages WHERE role = 'USER'")
        rows = c.fetchall()

        new_rules = []
        for _msg_id, conv_id, content, timestamp in rows:
            extracted = extract_rules(content)
            for rule in extracted:
                new_rules.append((rule, conv_id, timestamp))

        if new_rules:
            c.executemany(
                "INSERT OR IGNORE INTO user_profile (rule, source_conversation, timestamp) VALUES (?, ?, ?)",
                new_rules,
            )
            conn.commit()
        return len(new_rules)
    finally:
        conn.close()


if __name__ == "__main__":
    run_consolidation()
