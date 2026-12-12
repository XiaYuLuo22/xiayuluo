from datetime import datetime, timedelta, timezone
import time

from assistant.memory import MemoryStore


def test_temporary_covers_all_sessions_past_recent_context_limits(store, monkeypatch):
    session = store.create_session()["id"]
    old_user = "纸船项目放在 E 盘。"
    old_reply = "甲" * 19000 + "纸船项目的识别码是 XF-738。"
    start = time.monotonic()
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: start)
        store.append(session, "user", old_user)
        store.append(session, "assistant", old_reply)
        for index in range(16):
            store.append(session, "assistant", f"无关消息 {index} " + "乙" * 2000)

        clock.setattr(time, "monotonic", lambda: start + 3 * 3600)
        other = store.create_session()["id"]
        question = "纸船项目的识别码是哪个？"
        store.append(other, "user", question)
        recent, matched = store.chat_context(question, other)

    assert store.stats()["temporary"] == 19
    assert recent == [{"role": "user", "content": question}]
    assert any(item["tier"] == "temporary" and item["role"] == "assistant" and "XF-738" in item["content"]
               for item in matched)
    assert not any(item["content"] == question for item in matched)
    recent, matched = store.chat_context("纸船项目", session)
    assert len(recent) <= 12
    assert sum(len(item["content"]) for item in recent) <= 18000
    assert any(item["tier"] == "temporary" and item["role"] == "user" and item["content"] == old_user
               for item in matched)
    assert store.messages(session)[1]["content"] == old_reply


def test_restart_clears_only_temporary_memory(tmp_path):
    path = tmp_path / "persistent.sqlite3"
    first = MemoryStore(path)
    session = first.create_session()["id"]
    first.append(session, "user", "喜欢简洁的回复")
    first.append(session, "assistant", "旧纸船密码是 TL-301。")
    first.add("permanent", "喜欢中文", "fact")
    first.close()
    second = MemoryStore(path)
    try:
        assert second.working(session) == []
        assert len(second.messages(session)) == 2
        assert second.stats()["temporary"] == 0
        recent, matched = second.chat_context("旧纸船密码", session)
        assert not recent
        assert [(item["tier"], item["content"]) for item in matched] == [("permanent", "喜欢中文")]
        assert second.stats()["first"] == 1
        assert second.stats()["permanent"] == 1
    finally:
        second.close()


def test_retrieval_promotes_first_but_never_permanent(store):
    source = store.create_session()["id"]
    destination = store.create_session()["id"]
    store.append(source, "user", "项目使用 Python 编程")
    for _ in range(3):
        found = store.retrieve("Python 编程", destination)
        assert len(found) == 1
    item = store.list()[0]
    assert item["tier"] == "second"
    assert item["kind"] == "episode"  # Not silently inferred as a stable fact.
    assert item["uses"] == 3
    assert datetime.fromisoformat(item["expires_at"]) > datetime.now(timezone.utc) + timedelta(days=29)
    for _ in range(3):
        store.retrieve("Python 编程", destination)
    assert store.list()[0]["tier"] == "second"


def test_expired_memory_is_not_retrieved(store):
    item = store.add("first", "Python 编程", "episode")
    with store.db:
        store.db.execute("UPDATE memories SET expires_at=? WHERE id=?", ("2000-01-01T00:00:00+00:00", item["id"]))
    assert store.retrieve("Python 编程", "another-session") == []
    assert len(store.list()) == 1
    assert store.stats()["first"] == 0


def test_permanent_requires_explicit_save_or_move(store):
    item = store.add("second", "偏好简洁的回答", "fact")
    promoted = store.move(item["id"], "permanent")
    assert promoted["expires_at"] is None
    assert store.retrieve("偏好", "another")[0]["tier"] == "permanent"
    demoted = store.move(item["id"], "second")
    assert demoted["expires_at"] is not None
    assert store.delete_memory(item["id"])
    assert store.retrieve("偏好", "another") == []


def test_delete_session_preserves_all_memory_tiers(store):
    source = store.create_session()["id"]
    store.append(source, "user", "编程项目")
    store.append(source, "assistant", "完成了海蓝色界面草稿")
    other = store.create_session()["id"]
    store.add("second", "已经确认界面大小", source_session=source)
    store.add("permanent", "手动保存的偏好")
    assert store.delete_session(source)
    assert not store.has_session(source)
    assert store.messages(source) == []
    assert store.stats()["temporary"] == 2
    assert {item["tier"] for item in store.list()} == {"first", "second", "permanent"}
    # History import can reuse a deleted row ID. It does not create a conversational turn.
    with store.db:
        store.db.execute("INSERT INTO messages VALUES (1, ?, 'assistant', '导入旧项目', '2025-06-01')", (other,))
    recent, matched = store.chat_context("海蓝色界面", other)
    assert not recent
    assert ("temporary", "完成了海蓝色界面草稿") in [(item["tier"], item["content"]) for item in matched]


def test_clear_deletes_all_tiers_and_conversations(store):
    source = store.create_session()["id"]
    store.append(source, "user", "测试")
    store.add("permanent", "事实")
    store.clear()
    assert store.sessions() == []
    assert store.list() == []
    assert store.working(source) == []
    assert store.stats()["temporary"] == 0
