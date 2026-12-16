import os
import sys
import json
import re
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from harness import build_safe_fts_query, extract_cjk_terms, extract_keywords, open_db

DB_PATH = Path(
    os.environ.get("PERSISTENT_MEMORY_DB_PATH") or (Path(__file__).resolve().parent.parent / "memory.db")
)


def _configure_utf8_stdio():
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def extract_transcript_path(payload):
    if not isinstance(payload, dict):
        return None
    common = payload.get("common") if isinstance(payload.get("common"), dict) else {}
    return (
        payload.get("transcriptPath")
        or payload.get("transcript_path")
        or common.get("transcriptPath")
        or common.get("transcript_path")
    )


def derive_conv_id(payload, transcript_path=None):
    if isinstance(payload, dict):
        common = payload.get("common") if isinstance(payload.get("common"), dict) else {}
        conv_id = (
            payload.get("conversationId")
            or payload.get("conversation_id")
            or common.get("conversationId")
            or common.get("conversation_id")
        )
        if conv_id:
            return str(conv_id)
    if transcript_path:
        parts = Path(transcript_path).parts
        if ".system_generated" in parts:
            idx = parts.index(".system_generated")
            if idx > 0:
                return parts[idx - 1]
    return None


def extract_last_user_prompt(transcript_path):
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    step = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if step.get("type") == "USER_INPUT":
                    content = step.get("content")
                    if not isinstance(content, str):
                        continue
                    clean_content = re.sub(
                        r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>.*",
                        r"\1",
                        content,
                        flags=re.DOTALL,
                    ).strip()
                    return clean_content
    except Exception:
        return None
    return None


def search_memory(query, keywords, exclude_conv_id=None, db_path=None):
    target_db = Path(db_path) if db_path is not None else DB_PATH
    if not target_db.exists():
        return None

    conn = None
    try:
        conn = open_db(target_db)
        c = conn.cursor()

        if exclude_conv_id:
            c.execute(
                '''
                SELECT c.workspace, f.role, f.content, f.timestamp, bm25(messages_fts) as rank
                FROM messages_fts f
                JOIN conversations c ON f.conversation_id = c.id
                WHERE messages_fts MATCH ? AND f.conversation_id != ?
                ORDER BY rank
                LIMIT 8
                ''',
                (query, exclude_conv_id),
            )
        else:
            c.execute(
                '''
                SELECT c.workspace, f.role, f.content, f.timestamp, bm25(messages_fts) as rank
                FROM messages_fts f
                JOIN conversations c ON f.conversation_id = c.id
                WHERE messages_fts MATCH ?
                ORDER BY rank
                LIMIT 8
                ''',
                (query,),
            )

        results = c.fetchall()

        if not results:
            cjk_terms = extract_cjk_terms(keywords)
            if cjk_terms:
                like_clauses = " OR ".join("m.content LIKE ?" for _ in cjk_terms[:5])
                params = [f"%{term}%" for term in cjk_terms[:5]]
                exclude_sql = ""
                if exclude_conv_id:
                    exclude_sql = " AND m.conversation_id != ?"
                    params.append(exclude_conv_id)
                c.execute(
                    f'''
                    SELECT c.workspace, m.role, m.content, m.timestamp, 0.0 as rank
                    FROM messages m
                    JOIN conversations c ON m.conversation_id = c.id
                    WHERE ({like_clauses}){exclude_sql}
                    ORDER BY m.id DESC
                    LIMIT 8
                    ''',
                    params,
                )
                results = c.fetchall()

        if not results:
            return None

        deduped = []
        seen_prefixes = set()
        for row in results:
            prefix_key = re.sub(r"\s+", " ", row[2] or "").strip()[:160]
            if prefix_key in seen_prefixes:
                continue
            seen_prefixes.add(prefix_key)
            deduped.append(row)
            if len(deduped) >= 3:
                break

        formatted_results = ["<PROACTIVE_MEMORY>"]
        formatted_results.append("The system has automatically retrieved relevant past context based on your prompt:\n")

        for workspace, role, content, timestamp, _rank in deduped:
            content_lower = content.lower()
            first_keyword = next((kw for kw in keywords if kw in content_lower), None)

            if first_keyword:
                idx = content_lower.find(first_keyword)
                start_idx = max(0, idx - 500)
                end_idx = min(len(content), idx + 500)
                prefix = "...\n" if start_idx > 0 else ""
                suffix = "\n..." if end_idx < len(content) else ""
                context_snippet = prefix + content[start_idx:end_idx] + suffix
            else:
                context_snippet = content[:1000] + ("\n..." if len(content) > 1000 else "")

            formatted_results.append(
                f"Project: {workspace}\n"
                f"Date: {timestamp}\n"
                f"Role: {role}\n"
                f"Context:\n{context_snippet}\n"
                f"{'-' * 40}"
            )

        formatted_results.append("</PROACTIVE_MEMORY>")
        return "\n".join(formatted_results)
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()


def main():
    _configure_utf8_stdio()
    try:
        input_data = sys.stdin.read()
        payload = json.loads(input_data)
    except Exception:
        print(json.dumps({}))
        return

    transcript_path = extract_transcript_path(payload)
    if not transcript_path:
        print(json.dumps({}))
        return

    prompt = extract_last_user_prompt(transcript_path)
    if not prompt:
        print(json.dumps({}))
        return

    keywords = extract_keywords(prompt)
    fts_query = build_safe_fts_query(prompt)
    if not fts_query:
        print(json.dumps({}))
        return

    conv_id = derive_conv_id(payload, transcript_path)
    memory_context = search_memory(fts_query, keywords, exclude_conv_id=conv_id)

    if memory_context:
        output = {
            "injectSteps": [
                {
                    "ephemeralMessage": memory_context
                }
            ]
        }
        print(json.dumps(output))
    else:
        print(json.dumps({}))


if __name__ == "__main__":
    main()
