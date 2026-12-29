#!/usr/bin/env python3
"""待投递通知队列：把「确认事件」与「投递成功」解耦，修复静默/推送失败导致的永久漏推。

背景（P0 漏推根因）：
    旧逻辑在推送前就把 ``state.json`` / ``post_tracking.json`` 更新为新基线，
    再用「旧基线 != 新基线」决定是否推送。一旦静默或推送失败，基线已前进，
    下一轮便不再触发，注释中「下一轮可补推」实际不会发生。

契约：
    1. 检测到开播 / 新作品事件后立即构造通知内容并入队（``enqueue``）；
    2. 每轮检测开始时先调用 ``flush`` 补投队列中的条目（按去重账本幂等）；
    3. 仅当投递成功才 ``notify_dedup.record`` 并将条目出队；失败保留待下轮重试；
    4. 条目超过 ``MAX_AGE_SECONDS`` 自动丢弃，避免投递数小时前的过期通知；
    5. 队列文件纳入 Git 持久化与 ``merge_state.py`` 语义合并，跨 run 不丢。
"""

import json
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import common
import notify_dedup
import push_utils

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
PENDING_FILE = os.environ.get("BLIVE_PENDING_FILE") or os.path.join(REPO_DIR, "pending_push.json")

# 超过 12 小时的待投递事件不再补发（避免凌晨静默后中午推送「开播了」）
MAX_AGE_SECONDS = 12 * 3600
MAX_ENTRIES = 500


def load_pending(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """读取队列；损坏或格式异常时返回空列表，绝不阻断主流程。"""
    data = common.load_json_file(path or PENDING_FILE, [])
    return [x for x in data if isinstance(x, dict) and x.get("key")] if isinstance(data, list) else []


def save_pending(items: List[Dict[str, Any]], path: Optional[str] = None) -> None:
    """原子写回队列（截断到 MAX_ENTRIES）。"""
    common.save_json_file(path or PENDING_FILE, items[-MAX_ENTRIES:])


def prune_pending(now: Optional[float] = None, path: Optional[str] = None) -> int:
    """丢弃过期条目，返回丢弃数量。"""
    now = now if now is not None else time.time()
    items = load_pending(path)
    kept = [x for x in items if (now - float(x.get("detected_at") or 0)) < MAX_AGE_SECONDS]
    if len(kept) != len(items):
        save_pending(kept, path)
    return len(items) - len(kept)


def enqueue(item: Dict[str, Any], path: Optional[str] = None) -> bool:
    """入队一条待投递事件。同 key 已存在时仅刷新错误/重试信息，不重复堆积。

    Returns:
        True 表示已入队/已更新，False 表示参数不完整。
    """
    key = item.get("key")
    if not key or not item.get("title"):
        return False
    now = time.time()
    items = [x for x in load_pending(path) if (now - float(x.get("detected_at") or 0)) < MAX_AGE_SECONDS]
    entry = {
        "key": key,
        "kind": item.get("kind") or ("post" if str(key).startswith("post:") else "live"),
        "platform": item.get("platform", ""),
        "rid": str(item.get("rid", "")),
        "name": item.get("name", ""),
        "ctx": item.get("ctx") or {},
        "title": item["title"],
        "desp": item.get("desp", ""),
        "detected_at": float(item.get("detected_at") or now),
        "attempts": 0,
        "last_error": "",
    }
    for i, old in enumerate(items):
        if old.get("key") == key:
            entry["attempts"] = int(old.get("attempts") or 0)
            entry["last_error"] = old.get("last_error", "")
            items[i] = entry
            save_pending(items, path)
            return True
    items.append(entry)
    save_pending(items, path)
    return True


def _silence_active(cfg_all: Dict[str, Any], silence_cfg: Optional[Dict[str, Any]], now: datetime) -> bool:
    silence = silence_cfg if silence_cfg is not None else common.load_silence_cfg(
        json.dumps(cfg_all, ensure_ascii=False) if cfg_all else ""
    )
    return common.should_skip_by_silence(now, silence)


def flush(
    cfg_all: Optional[Dict[str, Any]] = None,
    silence_cfg: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    sender=None,
    path: Optional[str] = None,
) -> Dict[str, int]:
    """补投队列中尚未投递的事件（静默期跳过；按通道路由分组，成功才出队）。

    Args:
        cfg_all: 完整 BLIVE_CONFIG（路由/模板/静默配置）。
        silence_cfg: 已解析的静默配置；None 时由 cfg_all 解析。
        now: 当前北京时间（可注入测试）。
        sender: 发送函数，签名同 ``push_utils.dispatch_event``；默认真实投递。
        path: 队列文件路径覆写（测试用）。

    Returns:
        ``{"delivered": n, "failed": n, "silenced": n, "expired": n}``。
    """
    cfg_all = cfg_all or {}
    now = now or common.bjnow()
    send = sender or push_utils.dispatch_event
    stats = {"delivered": 0, "failed": 0, "silenced": 0, "expired": 0}
    stats["expired"] = prune_pending(now=time.time(), path=path)
    items = load_pending(path)
    # 若另一 run 已成功投递同一 key（远端账本合并后可见），直接出队，杜绝重复推送
    items = [x for x in items if notify_dedup.should_notify(x["key"], cooldown=notify_dedup.PERMANENT)]
    save_pending(items, path)
    if not items:
        return stats
    if _silence_active(cfg_all, silence_cfg, now):
        stats["silenced"] = len(items)
        return stats

    # 按通道路由分组（与 check_status.py 主链路同口径）
    groups: Dict[str, Dict[str, Any]] = {}
    for idx, item in enumerate(items):
        ctx = item.get("ctx") or {}
        ch = common.resolve_channel(cfg_all, {
            "platform": ctx.get("platform") or item.get("platform"),
            "tag": ctx.get("tag"),
            "event": ctx.get("event") or ("new_post" if item.get("kind") == "post" else "live_on"),
        })
        gid = ch.get("id") or "default"
        g = groups.setdefault(gid, {"indices": [], "ctx": ctx})
        g["indices"].append(idx)

    delivered_keys = set()
    for gid, g in groups.items():
        idxs = g["indices"]
        if len(idxs) == 1:
            it = items[idxs[0]]
            title, desp = it["title"], it.get("desp", "")
        else:
            title = f"🔔 {len(idxs)}条待补推通知"
            desp = "\n\n---\n\n".join(f"### {items[i]['title']}\n{items[i].get('desp', '')}" for i in idxs)
        try:
            res = send(cfg_all, g["ctx"], title, desp)
            ok = bool(res and getattr(res, "ok", False))
            err = "" if ok else str(getattr(res, "last_error", None) or "未知错误")[:200]
        except Exception as e:  # noqa: BLE001
            ok, err = False, str(e)[:200]
        if ok:
            # 批量记录去重：关闭逐条远端回写，最后统一 push_to_remote 一次
            old_flag = os.environ.get("DEDUP_PUSH_REMOTE")
            os.environ["DEDUP_PUSH_REMOTE"] = "0"
            try:
                for i in idxs:
                    notify_dedup.record(items[i]["key"])
            finally:
                if old_flag is None:
                    os.environ.pop("DEDUP_PUSH_REMOTE", None)
                else:
                    os.environ["DEDUP_PUSH_REMOTE"] = old_flag
            if (old_flag or "1") not in ("0", "false", "False", ""):
                notify_dedup.push_to_remote()
            delivered_keys.update(items[i]["key"] for i in idxs)
            stats["delivered"] += len(idxs)
        else:
            for i in idxs:
                items[i]["attempts"] = int(items[i].get("attempts") or 0) + 1
                items[i]["last_error"] = err
            stats["failed"] += len(idxs)

    # 仅成功投递的条目出队，失败条目保留（含 attempts/last_error 供排障）
    save_pending([x for x in items if x.get("key") not in delivered_keys], path)
    return stats
