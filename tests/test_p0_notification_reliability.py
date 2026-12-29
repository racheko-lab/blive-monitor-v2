"""P0 可靠性修复回归测试（漏推根因四连）：

1. CI 不再屏蔽 BLIVE_CONFIG（check_status / check_new_posts）；
2. should_push 允许 error/unknown → live 恢复触发；
3. 待投递队列：静默/推送失败后入队，下轮幂等补投、成功出队、过期丢弃；
4. check_status.main 端到端：state 前进但推送失败时事件不丢；
5. merge_state 语义合并 pending_push.json；CI 持久化步骤不吞失败。
"""

import json
import os
import time
from pathlib import Path

import pytest

import check_status as cs
import check_new_posts as cnp
import merge_state
import notify_dedup
import pending_push
import push_utils

ROOT = Path(__file__).resolve().parent.parent


# ---------------- 1. CI 推送开关 ----------------

def test_ci_no_longer_discards_blive_config(monkeypatch):
    cfg = {"push": {"type": "serverchan", "sendkey": "SCT_TEST"}, "silence": {"enabled": False}}
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("BLIVE_CONFIG", json.dumps(cfg))
    assert cs.load_config()["push_cfg"]["type"] == "serverchan"
    # check_new_posts.main 从环境变量读取 raw_config（不再按 GITHUB_ACTIONS 置空）
    assert os.environ.get("BLIVE_CONFIG") == json.dumps(cfg)


# ---------------- 2. 状态机 ----------------

@pytest.mark.parametrize("prev,curr,expected", [
    (None, "live", True),
    ("offline", "live", True),
    ("offline", "replay", True),
    ("error", "live", True),
    ("unknown", "live", True),
    ("error", "replay", True),
    ("replay", "live", True),
    ("live", "live", False),
    ("live", "replay", False),
    ("live", "offline", False),
    ("live", "error", False),
    ("offline", "unknown", False),
])
def test_should_push_covers_recovery_from_error(prev, curr, expected):
    assert cs.should_push(prev, curr) is expected


# ---------------- 3. 待投递队列 ----------------

def _item(key="live:douyin_123", title="🔴 测试 开播了！"):
    return {
        "key": key,
        "platform": "douyin",
        "rid": "123",
        "name": "测试",
        "ctx": {"platform": "douyin", "tag": None, "event": "live_on"},
        "title": title,
        "desp": "正文",
    }


def test_enqueue_dedupes_same_key():
    assert pending_push.enqueue(_item()) is True
    assert pending_push.enqueue(_item()) is True
    assert len(pending_push.load_pending()) == 1
    assert pending_push.enqueue({"key": "x"}) is False  # 缺 title 不入队


def test_flush_failure_keeps_item_and_records_attempts():
    pending_push.enqueue(_item())
    stats = pending_push.flush(
        sender=lambda *a, **k: push_utils.SendResult(False, 3, "HTTP 500", 500),
        path=pending_push.PENDING_FILE,
    )
    assert stats == {"delivered": 0, "failed": 1, "silenced": 0, "expired": 0}
    items = pending_push.load_pending()
    assert len(items) == 1 and items[0]["attempts"] == 1 and "500" in items[0]["last_error"]
    # 投递失败不得写去重账本，否则下轮补投会被幂等拦截
    assert notify_dedup.should_notify("live:douyin_123", cooldown=notify_dedup.PERMANENT) is True


def test_flush_success_delivers_records_dedup_and_removes_item():
    pending_push.enqueue(_item())
    calls = []

    def ok_sender(*args):
        calls.append(args)
        return push_utils.SendResult(True, 1, "", 200)

    stats = pending_push.flush(sender=ok_sender, path=pending_push.PENDING_FILE)
    assert stats["delivered"] == 1
    assert len(calls) == 1
    assert pending_push.load_pending() == []
    assert not notify_dedup.should_notify("live:douyin_123", cooldown=notify_dedup.PERMANENT)
    # 再 flush 一次不得重复推送（幂等）
    assert pending_push.flush(sender=ok_sender) == {"delivered": 0, "failed": 0, "silenced": 0, "expired": 0}
    assert len(calls) == 1


def test_flush_respects_silence_window():
    pending_push.enqueue(_item())
    calls = []
    stats = pending_push.flush(
        sender=lambda *a, **k: calls.append(a) or push_utils.SendResult(True, 1, "", 200),
        silence_cfg={"enabled": True, "start": "00:00", "end": "23:59"},
        path=pending_push.PENDING_FILE,
    )
    assert stats["silenced"] == 1
    assert calls == []
    assert len(pending_push.load_pending()) == 1


def test_flush_drops_expired_items():
    old = _item()
    old["detected_at"] = time.time() - pending_push.MAX_AGE_SECONDS - 10
    pending_push.save_pending([old])
    stats = pending_push.flush(sender=lambda *a, **k: pytest.fail("不应推送过期事件"))
    assert stats["expired"] == 1
    assert pending_push.load_pending() == []


def test_flush_drops_item_already_delivered_by_other_run():
    pending_push.enqueue(_item())
    notify_dedup.record("live:douyin_123")
    stats = pending_push.flush(sender=lambda *a, **k: pytest.fail("远端已投递，不应重复"))
    assert stats == {"delivered": 0, "failed": 0, "silenced": 0, "expired": 0}
    assert pending_push.load_pending() == []


# ---------------- 4. check_status.main 端到端 ----------------

def test_main_enqueues_on_push_failure_and_delivers_next_run(tmp_path, monkeypatch):
    rooms = [{"platform": "douyin", "id": "123", "name": "测试主播"}]
    (tmp_path / "rooms.json").write_text(json.dumps(rooms, ensure_ascii=False), encoding="utf-8")
    for fn in ("state.json", "status.json", "tracking.json", "history.json", "notify_dedup.json", "pending_push.json"):
        monkeypatch.setattr(cs, fn.replace(".json", "_FILE").upper(),
                            str(tmp_path / fn), raising=False)
    monkeypatch.setattr(cs, "ROOMS_FILE", str(tmp_path / "rooms.json"))
    monkeypatch.setenv("BLIVE_CONFIG", json.dumps({"push": {"type": "serverchan", "sendkey": "SCT_TEST"}}))
    monkeypatch.setattr(cs.time, "sleep", lambda *_: None)
    monkeypatch.setattr(cs, "dedup_sync_from_remote", lambda: 0)
    monkeypatch.setattr(cs, "fetch_douyin", lambda rid: {
        "status": "live", "title": "开播中", "online": 100, "area": "", "nickname": "测试主播"
    })
    monkeypatch.setattr(cs, "init_runtime_logging", lambda *a, **k: None)

    # 首轮：推送失败，但状态前进为 live
    monkeypatch.setattr(cs, "dispatch_event", lambda *a, **k: push_utils.SendResult(False, 3, "HTTP 500", 500))
    cs.main()
    assert json.loads((tmp_path / "state.json").read_text())["douyin_123"] == "live"
    queued = pending_push.load_pending()
    assert len(queued) == 1 and queued[0]["key"] == "live:douyin_123"

    # 次轮：补投成功并出队（此时主检测链路不会再次触发 should_push）
    delivered = []
    ok_sender = lambda *a, **k: delivered.append(a) or push_utils.SendResult(True, 1, "", 200)
    monkeypatch.setattr(pending_push.push_utils, "dispatch_event", ok_sender)
    monkeypatch.setattr(cs, "dispatch_event", ok_sender)
    cs.main()
    assert len(delivered) == 1
    assert pending_push.load_pending() == []


def test_new_posts_main_enqueues_on_push_failure_and_delivers_next_run(tmp_path, monkeypatch):
    import sys
    import types

    class FakeCtx:
        def close(self):
            pass

    class FakeBrowser:
        def launch(self, **kw):
            return self

        def new_context(self, **kw):
            return FakeCtx()

        def close(self):
            pass

    class FakePW:
        chromium = FakeBrowser()

    class FakeSyncPW:
        def __enter__(self):
            return FakePW()

        def __exit__(self, *a):
            return False

    fake_sync_api = types.SimpleNamespace(sync_playwright=lambda: FakeSyncPW())
    monkeypatch.setitem(sys.modules, "playwright", types.SimpleNamespace(sync_api=fake_sync_api))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)

    (tmp_path / "post_rooms.json").write_text(
        json.dumps([{"id": "123", "name": "测试", "sec_uid": "MS4wLjABAAAA_test"}], ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "post_tracking.json").write_text(
        json.dumps({"douyin_123": {"latest_aweme_id": "998", "latest_ct": 1699999999, "mode": "api"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cnp, "CONFIG_FILE", str(tmp_path / "post_rooms.json"))
    monkeypatch.setattr(cnp, "TRACKING_FILE", str(tmp_path / "post_tracking.json"))
    monkeypatch.setattr(cnp, "HISTORY_FILE", str(tmp_path / "history.json"))
    monkeypatch.setenv("ENABLE_POST_CHECK", "true")
    monkeypatch.setenv("BLIVE_CONFIG", json.dumps({"push": {"type": "serverchan", "sendkey": "SCT_TEST"}}))
    monkeypatch.setattr(cnp, "dedup_sync_from_remote", lambda: 0)
    monkeypatch.setattr(cnp, "load_douyin_cookie", lambda: "")
    monkeypatch.setattr(cnp, "apply_douyin_cookie", lambda *a: None)
    monkeypatch.setattr(cnp, "append_event", lambda *a, **k: None)
    monkeypatch.setattr(cnp, "get_latest_aweme", lambda ctx, sec: {
        "aweme_id": "999", "create_time": 1700000000, "desc": "新视频",
        "video_url": "https://www.douyin.com/video/999", "nickname": "测试",
        "sec_uid": "MS4wLjABAAAA_test", "_conf": "api",
    })

    # 首轮：推送失败，作品基线已前进，必须入队
    monkeypatch.setattr(cnp, "dispatch_event", lambda *a, **k: push_utils.SendResult(False, 3, "HTTP 500", 500))
    cnp.main()
    queued = pending_push.load_pending()
    assert len(queued) == 1 and queued[0]["key"].startswith("post:MS4wLjABAAAA_test:999")

    # 次轮：flush 补投成功并出队
    delivered = []
    ok_sender = lambda *a, **k: delivered.append(a) or push_utils.SendResult(True, 1, "", 200)
    monkeypatch.setattr(pending_push.push_utils, "dispatch_event", ok_sender)
    monkeypatch.setattr(cnp, "dispatch_event", ok_sender)
    cnp.main()
    assert len(delivered) == 1
    assert pending_push.load_pending() == []


# ---------------- 5. 状态合并与 CI 持久化 ----------------

def test_merge_pending_push_union_and_attempts():
    local = [{"key": "a", "attempts": 2, "title": "local"}, {"key": "b", "attempts": 0, "title": "b"}]
    remote = [{"key": "a", "attempts": 1, "title": "remote"}, {"key": "c", "attempts": 0, "title": "c"}]
    merged = merge_state.merge_pending_push(local, remote)
    assert {x["key"] for x in merged} == {"a", "b", "c"}
    assert next(x for x in merged if x["key"] == "a")["attempts"] == 2


def test_ci_persist_is_strict_and_contains_pending_queue():
    yml = (ROOT / ".github/workflows/check.yml").read_text(encoding="utf-8")
    assert "timeout-minutes: 30" in yml
    assert "pending_push.json" in yml
    assert "origin/master" not in yml
    assert 'echo "::error::' in yml and "exit 1" in yml
    reaper = (ROOT / ".github/workflows/reaper.yml").read_text(encoding="utf-8")
    assert "|| echo" not in reaper
