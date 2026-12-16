import os
import sys
from pathlib import Path
from mcp.server.fastmcp import FastMCP

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from harness import init_db, build_safe_fts_query, extract_cjk_terms, extract_keywords

# Initialize FastMCP server
mcp = FastMCP("PersistentMemory")

DB_PATH = Path(
    os.environ.get("PERSISTENT_MEMORY_DB_PATH") or (Path(__file__).resolve().parent.parent / "memory.db")
)


@mcp.tool()
def search_past_memory(query: str, limit: int = 5) -> str:
    """
    Search past conversations across all projects in the persistent memory database.
    Use this tool whenever you need to recall past solutions, bug fixes, or context.

    Args:
        query: The search query to look for in past messages.
        limit: Maximum number of messages to return.
    """
    conn = None
    try:
        fts_query = build_safe_fts_query(query)
        if not fts_query:
            return f"No past memory found for query: '{query}'"

        keywords = extract_keywords(query)
        safe_limit = max(1, min(int(limit), 50))

        conn = init_db(silent=True, db_path=DB_PATH)
        c = conn.cursor()

        c.execute(
            '''
            SELECT c.workspace, f.role, f.content, f.timestamp, bm25(messages_fts) as rank
            FROM messages_fts f
            JOIN conversations c ON f.conversation_id = c.id
            WHERE messages_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            ''',
            (fts_query, safe_limit),
        )
        results = c.fetchall()

        if not results:
            cjk_terms = extract_cjk_terms(keywords)
            if cjk_terms:
                like_clauses = " OR ".join("m.content LIKE ?" for _ in cjk_terms[:5])
                params = [f"%{term}%" for term in cjk_terms[:5]]
                params.append(safe_limit)
                c.execute(
                    f'''
                    SELECT c.workspace, m.role, m.content, m.timestamp, 0.0 as rank
                    FROM messages m
                    JOIN conversations c ON m.conversation_id = c.id
                    WHERE ({like_clauses})
                    ORDER BY m.id DESC
                    LIMIT ?
                    ''',
                    params,
                )
                results = c.fetchall()

        if not results:
            return f"No past memory found for query: '{query}'"

        formatted_results = [f"--- Search Results for '{query}' ---"]
        for workspace, role, content, timestamp, rank in results:
            content_lower = content.lower()
            first_keyword = next((kw for kw in keywords if kw in content_lower), None)

            if first_keyword:
                idx = content_lower.find(first_keyword)
                start_idx = max(0, idx - 1000)
                end_idx = min(len(content), idx + 1000)

                prefix = "...\n" if start_idx > 0 else ""
                suffix = "\n..." if end_idx < len(content) else ""

                context_snippet = prefix + content[start_idx:end_idx] + suffix
            else:
                context_snippet = content[:2000] + ("\n..." if len(content) > 2000 else "")

            formatted_results.append(
                f"Project: {workspace}\n"
                f"Date: {timestamp}\n"
                f"Role: {role}\n"
                f"Relevance: {rank:.2f}\n"
                f"Context:\n{context_snippet}\n"
                f"{'-' * 40}"
            )

        return "\n".join(formatted_results)
    except Exception as e:
        return f"Error searching memory: {str(e)}"
    finally:
        if conn is not None:
            conn.close()


@mcp.tool()
def get_user_profile() -> str:
    """
    Get the consolidated user profile containing explicit rules, preferences, and long-term instructions.
    Always check this to ensure you are following the user's coding style and preferences.
    """
    conn = None
    try:
        conn = init_db(silent=True, db_path=DB_PATH)
        c = conn.cursor()
        c.execute("SELECT rule, timestamp FROM user_profile ORDER BY timestamp DESC")
        results = c.fetchall()

        if not results:
            return "No consolidated rules or preferences found yet."

        formatted = ["--- Consolidated User Profile ---"]
        for rule, timestamp in results:
            formatted.append(f"[{timestamp}] {rule}")

        return "\n".join(formatted)
    except Exception as e:
        return f"Error reading user profile: {str(e)}"
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    mcp.run(transport="stdio")
