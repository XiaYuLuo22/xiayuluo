"""Four retention tiers: temporary, first, second, and permanent.

Recency/reinforcement affect retrieval, never silently delete a user's memories.
"""
from datetime import datetime, timedelta, timezone
from heapq import nlargest
from itertools import chain
import math
from pathlib import Path
import re
import sqlite3
from threading import RLock
from uuid import uuid4


def now():
    return datetime.now(timezone.utc).isoformat()


def terms(text):
    # Chinese bigrams allow local search without a tokenizer service or embedding API.
    words = re.findall(r"[a-z0-9_]+", text.lower())
    for chunk in re.findall(r"[\u4e00-\u9fff]+", text):
        words.extend(chunk[i:i + 2] for i in range(max(1, len(chunk) - 1)))
    return set(words)


class MemoryStore:
    def __init__(self, path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA temp_store=MEMORY")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, id);
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, tier TEXT NOT NULL CHECK(tier IN ('first', 'second', 'permanent')),
                    kind TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,
                    accessed_at TEXT NOT NULL, expires_at TEXT,
                    uses INTEGER NOT NULL DEFAULT 0, source_session TEXT
                );
                CREATE TABLE IF NOT EXISTS companion_history (
                    id INTEGER PRIMARY KEY, message TEXT NOT NULL, next_topic TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS companion_style (
                    id INTEGER PRIMARY KEY, short INTEGER NOT NULL, casual INTEGER NOT NULL
                );
                CREATE TEMP TABLE temporary_messages (
                    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL
                );
                CREATE INDEX temp.temporary_messages_session ON temporary_messages(session_id, id);
            """)

    def close(self):
        with self.lock:
            self.db.close()

    def create_session(self):
        session = {"id": uuid4().hex, "title": "新的对话", "created_at": now()}
        with self.lock, self.db:
            self.db.execute("INSERT INTO sessions VALUES (:id, :title, :created_at)", session)
        return session

    def has_session(self, session_id):
        with self.lock:
            return self.db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is not None

    def sessions(self):
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM sessions ORDER BY created_at DESC")]

    def messages(self, session_id):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM messages WHERE session_id=? ORDER BY created_at, id", (session_id,))]

    def append(self, session_id, role, content):
        if not content.strip():
            return
        with self.lock, self.db:
            self.db.execute("INSERT INTO messages(session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                            (session_id, role, content, now()))
            # The in-memory context has its own lifetime and sequence apart from history.
            self.db.execute("INSERT INTO temporary_messages(session_id, role, content) VALUES (?, ?, ?)",
                            (session_id, role, content))
            if role == "user":
                self.db.execute("UPDATE sessions SET title=? WHERE id=? AND title='新的对话'",
                                (content[:28], session_id))
                self.add("first", content[:2000], "episode", session_id)

    def working(self, session_id, max_messages=12, budget=18000):
        """Build the bounded recent window for the model from this run's messages."""
        with self.lock:
            rows = self.db.execute("""
                SELECT role, content FROM temporary_messages
                WHERE session_id=? ORDER BY id DESC LIMIT ?
                """, (session_id, max(0, max_messages))).fetchall()
        result = []
        for row in rows:
            if budget <= 0:
                break
            content = row["content"][-budget:]
            result.append({"role": row["role"], "content": content})
            budget -= len(content)
        return list(reversed(result))

    def append_companion(self, message, next_topic):
        with self.lock, self.db:
            self.db.execute("INSERT INTO companion_history(message, next_topic, created_at) VALUES (?, ?, ?)",
                            (message, next_topic, now()))

    def recent_companion(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM companion_history ORDER BY id DESC LIMIT 4").fetchall()
        return [dict(row) for row in reversed(rows)]

    def remember_companion_style(self, *, short, casual):
        """Keep recent style observations without copying the message text."""
        with self.lock, self.db:
            row = self.db.execute("INSERT INTO companion_style(short, casual) VALUES (?, ?)", (short, casual))
            self.db.execute("DELETE FROM companion_style WHERE id <= ?", (row.lastrowid - 24,))

    def companion_style(self):
        with self.lock:
            count, short, casual = self.db.execute(
                "SELECT count(*), sum(short), sum(casual) FROM companion_style").fetchone()
        if count < 3:
            return None
        return {'length': '偏短' if short * 2 >= count else '适中',
                'tone': '轻松，偶尔带语气词' if casual * 3 >= count else '随和直白'}

    def recall_companion(self, query):
        """Find related earlier lines while keeping the latest spoken context."""
        keywords = sorted(terms(query[:160]), key=lambda word: (-len(word), word))[:24]
        related = []
        with self.lock:
            recent = self.recent_companion()
            if keywords and recent and recent[0]["id"] > 1:
                # Repeat fixed SQL fragments and bind the search terms as parameters.
                score = " + ".join("(instr(lower(message), ?) > 0)" for _ in keywords)
                related = self.db.execute(f"""
                    SELECT id, message, created_at FROM (
                        SELECT id, message, created_at, {score} AS relevance
                        FROM companion_history WHERE id<?
                    ) WHERE relevance>0 ORDER BY relevance DESC, id DESC LIMIT 3
                    """, (*keywords, recent[0]["id"])).fetchall()
        return [{"message": row["message"], "created_at": row["created_at"]}
                for row in sorted([*related, *recent], key=lambda item: item["id"])]

    def add(self, tier, content, kind="fact", source_session=None):
        if tier not in {"first", "second", "permanent"}:
            raise ValueError("无效的记忆层级")
        if kind not in {"episode", "fact", "procedure"}:
            raise ValueError("无效的记忆类型")
        expires_at = None if tier == "permanent" else (
            datetime.now(timezone.utc) + timedelta(days=7 if tier == "first" else 30)).isoformat()
        item = {"id": uuid4().hex, "tier": tier, "kind": kind, "content": content.strip(),
                "created_at": now(), "accessed_at": now(), "expires_at": expires_at,
                "uses": 0, "source_session": source_session}
        if not item["content"]:
            raise ValueError("记忆内容不能为空")
        with self.lock, self.db:
            duplicate = self.db.execute("SELECT * FROM memories WHERE tier=? AND content=? AND kind=? AND source_session IS ?",
                                        (tier, item["content"], kind, source_session)).fetchone()
            if duplicate:
                self.db.execute("UPDATE memories SET expires_at=?, accessed_at=? WHERE id=?",
                                (expires_at, item["accessed_at"], duplicate["id"]))
                refreshed = dict(duplicate)
                refreshed.update(expires_at=expires_at, accessed_at=item["accessed_at"])
                return refreshed
            self.db.execute("INSERT INTO memories VALUES (:id, :tier, :kind, :content, :created_at, :accessed_at, :expires_at, :uses, :source_session)", item)
        return item

    def list(self, tier=None):
        with self.lock:
            rows = self.db.execute("SELECT * FROM memories WHERE (? IS NULL OR tier=?) ORDER BY created_at DESC",
                                   (tier, tier))
            return [dict(row) for row in rows]

    def delete_memory(self, memory_id):
        with self.lock, self.db:
            return self.db.execute("DELETE FROM memories WHERE id=?", (memory_id,)).rowcount > 0

    def delete_session(self, session_id):
        with self.lock, self.db:
            return self.db.execute("DELETE FROM sessions WHERE id=?", (session_id,)).rowcount > 0

    def clear(self):
        with self.lock, self.db:
            self.db.execute("DELETE FROM sessions")
            self.db.execute("DELETE FROM memories")
            self.db.execute("DELETE FROM temporary_messages")
            self.db.execute("DELETE FROM companion_history")
            self.db.execute("DELETE FROM companion_style")
        with self.lock:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.execute("VACUUM")

    def _temporary_matches(self, query_terms, recent, episodes):
        recent_text = {(item["role"], item["content"]) for item in recent}
        rows = self.db.execute("""
            SELECT id, session_id, role, content FROM temporary_messages ORDER BY id DESC
            """)
        for row in rows:
            role, content = row["role"], row["content"]
            if (role, content) in recent_text or (role == "user" and (row["session_id"], content) in episodes):
                continue
            overlap = query_terms & terms(content)
            if overlap:
                if len(content) > 1500:
                    lowered = content.lower()
                    term = min(overlap, key=lambda word: (-len(word), lowered.find(word)))
                    start = max(0, lowered.find(term) - 300)
                    content = content[start:start + 1500]
                yield {"id": f"temporary-{row['id']}", "tier": "temporary", "kind": "episode",
                       "role": role, "content": content, "score": len(overlap) * 2 + 0.4}

    def chat_context(self, query, session_id):
        with self.lock:
            recent = self.working(session_id)
            return recent, self.retrieve(query, session_id, recent=recent)

    def retrieve(self, query, session_id, limit=6, *, recent=None):
        query_terms = terms(query)
        current_time = datetime.now(timezone.utc)
        candidates = []
        with self.lock:
            memories = [dict(row) for row in self.db.execute(
                "SELECT * FROM memories WHERE (expires_at IS NULL OR expires_at>?) AND (source_session IS NULL OR source_session<>?)",
                (now(), session_id))]
        for item in memories:
            overlap = len(query_terms & terms(item["content"]))
            age_days = max(0, (current_time - datetime.fromisoformat(item["accessed_at"])).total_seconds() / 86400)
            # Confirmed stable facts are useful even when wording doesn't overlap.
            base = 0.35 if item["kind"] == "fact" and item["tier"] in {"second", "permanent"} else 0
            if overlap or base:
                decay = 1 if item["tier"] == "permanent" else math.exp(-age_days / (7 if item["tier"] == "first" else 30))
                item["score"] = overlap * 2 + base + 0.2 * math.log1p(item["uses"]) + 0.2 * decay
                candidates.append(item)
        with self.lock, self.db:
            matches = candidates
            if recent is not None and query_terms:
                episodes = {(item["source_session"], item["content"]) for item in candidates if item["kind"] == "episode"}
                matches = chain(candidates, self._temporary_matches(query_terms, recent, episodes))
            selected = nlargest(limit, matches, key=lambda item: item["score"])
            for item in selected:
                if item["tier"] == "temporary":
                    continue
                uses = item["uses"] + 1
                tier = "second" if item["tier"] == "first" and uses >= 3 else item["tier"]
                expiry = None if tier == "permanent" else (current_time + timedelta(days=7 if tier == "first" else 30)).isoformat()
                self.db.execute("UPDATE memories SET uses=?, accessed_at=?, tier=?, expires_at=? WHERE id=?",
                                (uses, now(), tier, expiry, item["id"]))
                item.update(tier=tier, uses=uses, expires_at=expiry)
        return selected

    def stats(self):
        with self.lock:
            counts = {row[0]: row[1] for row in self.db.execute(
                "SELECT tier, count(*) FROM memories WHERE expires_at IS NULL OR expires_at>? GROUP BY tier", (now(),))}
            temporary = self.db.execute("SELECT count(*) FROM temporary_messages").fetchone()[0]
        return {"temporary": temporary,
                "first": counts.get("first", 0), "second": counts.get("second", 0),
                "permanent": counts.get("permanent", 0)}

    def move(self, memory_id, tier):
        if tier not in {"first", "second", "permanent"}:
            raise ValueError("无效的记忆层级")
        expires = None if tier == "permanent" else (datetime.now(timezone.utc) + timedelta(days=7 if tier == "first" else 30)).isoformat()
        with self.lock, self.db:
            if not self.db.execute("UPDATE memories SET tier=?, expires_at=?, source_session=NULL WHERE id=?",
                                   (tier, expires, memory_id)).rowcount:
                raise ValueError("记忆不存在")
        return next(item for item in self.list() if item["id"] == memory_id)
