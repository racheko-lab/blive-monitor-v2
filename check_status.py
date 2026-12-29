#!/usr/bin/env python3
"""
B站/抖音直播状态检测（GitHub Actions 用）

功能说明：
- B站: 官方 API 批量查询
- 抖音: 页面 SSR 数据提取（多种策略兜底）
- 状态变化时通过多通道推送（Bark / Server酱 / 企业微信 / PushPlus / Telegram）
- 更新 status.json / state.json / history.json / tracking.json
"""

import gzip
import http.cookiejar
import json
import os
import re
import time
import logging
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Any

# 公共工具（时间/JSON 读写），避免与 check_new_posts.py 重复定义
from common import (
    bjnow,
    load_json_file,
    save_json_file,
    DEFAULT_USER_AGENT,
    BEIJING_TZ,
    room_enabled,
    load_silence_cfg,
    should_skip_by_silence,
)
import common  # A2/A4 统一路由：common.resolve_channel / common.render_template（dispatch_event 同源）
# 多通道推送（与 check_new_posts.py 共用 push_utils.py）
from push_utils import load_push_cfg, dispatch_event, channel_to_push_cfg
# 通知去重账本：与状态持久化解耦的独立防线，杜绝重复推送
from notify_dedup import should_notify as dedup_should_notify, record as dedup_record, prune as dedup_prune, sync_from_remote as dedup_sync_from_remote
# 横切模块：运行时日志 + history 读写/上限（HISTORY_MAX 唯一来源）
from log_utils import (
    HISTORY_MAX, init_runtime_logging, load_history, append_history,
    type_from_status, level_from_type, dedupe_by_throttle,
)
# 级联清理（history 孤儿）：固化阶段裁剪已删房间的残留日志
import state_prune
# 待投递队列：解耦「确认开播」与「推送成功」，保证静默/失败后可补推
import pending_push

# ==================== 常量配置 ====================

# 文件路径
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(REPO_DIR, "state.json")
STATUS_FILE = os.path.join(REPO_DIR, "status.json")
HISTORY_FILE = os.path.join(REPO_DIR, "history.json")
TRACKING_FILE = os.path.join(REPO_DIR, "tracking.json")
ROOMS_FILE = os.path.join(REPO_DIR, "rooms.json")

# 历史日志保留条数：统一引用 log_utils.HISTORY_MAX（500，唯一来源），不再各自定义。

# HTTP 请求默认配置（DEFAULT_USER_AGENT 定义在 common.py，两脚本共用）
DEFAULT_TIMEOUT = 10
DEFAULT_RETRIES = 2

# 抖音状态码
DOUYIN_STATUS_LIVE = 2
DOUYIN_STATUS_OFFLINE = 4

# B站状态码映射
BILIBILI_STATUS_MAP = {
    0: "offline",
    1: "live",
    2: "replay",
}

# 小红书直播开播检测已于 2026-07-10 移除（无头 Chromium 渲染直播间方案；平台每次开播
# 短链会变、数据中心 IP 触发风控，维护成本高且误判/漏推难根除）。当前小红书直播监控未支持。

# ==================== 日志配置 ====================

# 统一走 log_utils 的运行时日志（控制台 + 文件轮转 + 结构化上下文）。
# 其余 logger.info/warning/error 调用零改动（account 缺省空串，兼容既有输出解析）。
init_runtime_logging()
logger = logging.getLogger(__name__)


# ==================== 工具函数 ====================
# bjnow / load_json_file / save_json_file 见 common.py（与 check_new_posts.py 共用）

# ==================== 配置加载 ====================

def load_config() -> Dict[str, Any]:
    """加载配置（rooms.json + 环境变量 BLIVE_CONFIG）"""
    # 从 rooms.json 加载房间列表
    rooms: List[Dict[str, str]] = []
    if os.path.exists(ROOMS_FILE):
        try:
            with open(ROOMS_FILE, "r", encoding="utf-8") as f:
                rooms = json.load(f)
        except (json.JSONDecodeError, IOError) as e:
            logger.error("加载 rooms.json 失败: %s", e)

    # 推送配置：多通道（serverchan/wecom/pushplus/bark/telegram），兼容旧 sendkey
    # CI 与本机均按 BLIVE_CONFIG 投递；跨进程重复由 notify_dedup 远端账本幂等拦截
    raw_config = os.environ.get("BLIVE_CONFIG", "{}")
    push_cfg = load_push_cfg(raw_config)
    # A3 静默时段：从 BLIVE_CONFIG.silence 解析（无则 {}，不静默）
    silence_cfg = load_silence_cfg(raw_config)
    # 完整配置（参与多通道路由 / 模板渲染）：供 dispatch_event 消费（A2/A4）
    cfg_all = json.loads(raw_config) if raw_config else {}

    return {
        "push_cfg": push_cfg,
        "silence": silence_cfg,
        "rooms": rooms,
        "cfg_all": cfg_all,
    }


# ==================== HTTP 请求 ====================

def fetch_with_retry(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    retries: int = DEFAULT_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
) -> bytes:
    """带重试的 HTTP 请求

    Args:
        url: 请求 URL
        headers: 请求头
        retries: 重试次数
        timeout: 超时时间（秒）

    Returns:
        响应内容 bytes

    Raises:
        Exception: 所有重试都失败时抛出最后一次异常
    """
    last_err: Optional[Exception] = None
    # 只声明 gzip（不要加 deflate/br）：本机出口代理会截断大响应，抖音页面
    # 未压缩约 900KB 常被截断（IncompleteRead），gzip 后约 170KB 可完整到达；
    # 实测 "gzip, deflate" 会被协商成 deflate 并同样截断，故只写 gzip。
    base_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept-Encoding": "gzip"}
    if headers:
        base_headers.update(headers)

    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=base_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw
        except Exception as e:
            last_err = e
            if i < retries:
                wait = 1 + 2 * i  # 递增间隔：1s、3s、5s...
                logger.debug("请求失败，%d秒后重试 (%d/%d): %s", wait, i + 1, retries, e)
                time.sleep(wait)

    assert last_err is not None
    raise last_err


# ==================== B站 API ====================

def fetch_bilibili_batch(room_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """B站直播间批量检测 - getRoomBaseInfo 接口

    Args:
        room_ids: 直播间 ID 列表

    Returns:
        {room_id_str: {live_status, title, uname, online, ...}}

    Raises:
        Exception: API 返回错误时抛出
    """
    params = [("req_biz", "web_room_componet")]
    for rid in room_ids:
        params.append(("room_ids", rid))

    url = (
        "https://api.live.bilibili.com/xlive/web-room/v1/index/getRoomBaseInfo?"
        + urllib.parse.urlencode(params)
    )

    raw = fetch_with_retry(
        url,
        headers={
            "Referer": "https://live.bilibili.com/",
        },
    )

    data = json.loads(raw)
    if data.get("code") != 0:
        raise Exception(f"B站批量接口错误: code={data.get('code')}, msg={data.get('message')}")

    return data["data"]["by_room_ids"]


# ==================== 抖音数据提取（多种策略） ====================

def _extract_douyin_from_render_data(html: str) -> Optional[Dict[str, Any]]:
    """策略1: 从 RENDER_DATA 中提取房间数据"""
    # 尝试匹配房间状态数据（多种格式变体）
    patterns = [
        # 标准格式
        r'\\"id_str\\":\\"(\d+)\\",\\"status\\":(\d+),\\"status_str\\":\\"(\d+)\\",\\"title\\":\\"([^"\\]*)\\".*?\\"user_count_str\\":\\"(\d+)\\"',
        # 不带 status_str
        r'\\"id_str\\":\\"(\d+)\\",\\"status\\":(\d+),\\"title\\":\\"([^"\\]*)\\".*?\\"user_count_str\\":\\"(\d+)\\"',
        # user_count 是数字
        r'\\"id_str\\":\\"(\d+)\\",\\"status\\":(\d+),\\"title\\":\\"([^"\\]*)\\".*?\\"user_count\\":(\d+)',
    ]

    for pattern in patterns:
        match = re.search(pattern, html)
        if match:
            groups = match.groups()
            # 根据匹配组数解析
            if len(groups) == 5:
                _, status_code, _, title, user_count = groups
            elif len(groups) == 4:
                _, status_code, title, user_count = groups
            else:
                continue

            try:
                status_code_int = int(status_code)
                user_count_int = int(user_count)
            except (ValueError, TypeError):
                continue

            status = "live" if status_code_int == DOUYIN_STATUS_LIVE else "offline"
            return {
                "status": status,
                "title": title,
                "online": user_count_int,
            }

    return None


def _extract_douyin_from_share_meta(html: str) -> Optional[Dict[str, Any]]:
    """策略2: 从分享 meta 标签提取"""
    # 检查是否直播中
    share_desc_match = re.search(
        r'shareDesc["\s]*value=["\s]*([^"]+)', html
    )
    if share_desc_match and "正在直播" in share_desc_match.group(1):
        title_match = re.search(
            r'shareTitle["\s]*value=["\s]*([^"]+)', html
        )
        title = title_match.group(1).replace("的直播", "") if title_match else ""
        return {
            "status": "live",
            "title": title,
            "online": 0,
        }

    # 检查是否已结束
    if "直播已结束" in html:
        return {
            "status": "offline",
            "title": "",
            "online": 0,
        }

    return None


def _extract_douyin_from_page_text(html: str) -> Optional[Dict[str, Any]]:
    """策略3: 从页面文本关键词推断"""
    # 直播中的特征文本
    live_indicators = ["正在直播", "直播中", "观看人数"]
    offline_indicators = ["直播已结束", "该主播暂无直播", "主播不在"]

    live_count = sum(1 for indicator in live_indicators if indicator in html)
    offline_count = sum(1 for indicator in offline_indicators if indicator in html)

    if live_count > offline_count and live_count >= 2:
        return {"status": "live", "title": "", "online": 0}
    if offline_count >= 1:
        return {"status": "offline", "title": "", "online": 0}

    return None


def _extract_douyin_no_room(html: str) -> Optional[Dict[str, Any]]:
    """策略4: 账号存在但无直播间数据（从未开播/长期未播）

    2026-12-28 实测 6 个账号（601914453 等）：页面完整、anchorInfo 有
    昵称/id_str，但 roomId 为空、SSR 无 room 状态对象，GitHub Actions
    那边同样解析失败，属账号特征而非 IP/网络问题。正常账号 roomId
    非空；不存在的账号连 anchorInfo/昵称都没有。故 anchor 存在 +
    roomId 为空 + 无直播中迹象 => offline（开播后 room 对象会出现，
    策略1 会优先命中 live，不会漏报）。
    """
    anchor = re.search(
        r'anchorInfo&quot;:\{&quot;nickname&quot;:&quot;([^&]+)&quot;'
        r'.*?&quot;id_str&quot;:&quot;(\d+)&quot;',
        html,
    ) or re.search(
        r'\\"anchorInfo\\":\{\\"nickname\\":\\"([^"\\]+)\\".*?\\"id_str\\":\\"(\d+)\\"',
        html,
    )
    if not anchor:
        return None
    room_ids = re.findall(r'&quot;roomId&quot;:&quot;([^&]*)&quot;', html) + re.findall(
        r'\\"roomId\\":\\"([^"\\]*)\\"', html
    )
    if (
        room_ids
        and all(not r or r.startswith("$") for r in room_ids)
        and "正在直播" not in html
    ):
        return {"status": "offline", "title": "暂无直播（无直播间数据）", "online": 0}
    return None


def _extract_douyin_nickname(html: str) -> str:
    """提取主播昵称"""
    # 从 nickname 字段提取
    for match in re.finditer(r'\\"nickname\\":\\"([^"\\]+)\\"', html):
        val = match.group(1)
        if val and val != "$undefined" and not val.startswith("$"):
            return val

    # 从 og:title 提取
    og_title_match = re.search(r'<meta[^>]*property="og:title"[^>]*content="([^"]+)"', html)
    if og_title_match:
        title = og_title_match.group(1)
        if "的直播" in title:
            return title.replace("的直播", "").strip()
        return title.strip()

    return ""


def _extract_douyin_sec_uid(html: str) -> str:
    """提取 sec_uid"""
    # 方法1: 直接查找 sec_uid 字段
    idx = html.find('sec_uid')
    if idx >= 0:
        start = html.find('\\"', idx + 10)
        if start >= 0:
            end = html.find('\\"', start + 2)
            if end >= 0 and end - start < 200:
                return html[start + 2 : end]

    # 方法2: 正则匹配
    match = re.search(r'\\"sec_uid\\":\\"([^"\\]+)\\"', html)
    if match:
        return match.group(1)

    return ""


def fetch_douyin(web_rid: str) -> Dict[str, Any]:
    """抖音直播间检测 - 多种策略兜底提取

    Args:
        web_rid: 直播间 web_rid

    Returns:
        直播间状态字典
    """
    url = f"https://live.douyin.com/{web_rid}"
    now_str = bjnow().strftime("%Y-%m-%d %H:%M:%S")

    try:
        raw = fetch_with_retry(
            url,
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
            retries=2,  # 失败自动重试 2 次（间隔递增，见 fetch_with_retry）
            timeout=15,
        )
        html = raw.decode("utf-8", errors="replace")
    except Exception as e:
        logger.warning("获取抖音页面失败 (%s): %s", web_rid, e)
        return {
            "status": "error",
            "title": f"获取失败: {str(e)}",
            "online": 0,
            "area": "",
            "nickname": "",
            "sec_uid": "",
            "time": now_str,
        }

    # 提取公共字段
    nickname = _extract_douyin_nickname(html)
    sec_uid = _extract_douyin_sec_uid(html)

    # 策略1: 从 RENDER_DATA 提取（最准确）
    result = _extract_douyin_from_render_data(html)
    if result:
        result.update(
            {
                "area": "",
                "nickname": nickname,
                "sec_uid": sec_uid,
                "time": now_str,
            }
        )
        logger.debug("抖音策略1成功 (RENDER_DATA): %s", web_rid)
        return result

    # 策略2: 从分享 meta 提取
    result = _extract_douyin_from_share_meta(html)
    if result:
        result.update(
            {
                "area": "",
                "nickname": nickname,
                "sec_uid": sec_uid,
                "time": now_str,
            }
        )
        logger.debug("抖音策略2成功 (share_meta): %s", web_rid)
        return result

    # 策略3: 页面文本关键词推断（兜底）
    result = _extract_douyin_from_page_text(html)
    if result:
        result.update(
            {
                "area": "",
                "nickname": nickname,
                "sec_uid": sec_uid,
                "time": now_str,
            }
        )
        logger.debug("抖音策略3成功 (page_text): %s", web_rid)
        return result

    # 策略4: 账号存在但无直播间数据（从未开播/长期未播）
    result = _extract_douyin_no_room(html)
    if result:
        result.update(
            {
                "area": "",
                "nickname": nickname,
                "sec_uid": sec_uid,
                "time": now_str,
            }
        )
        logger.debug("抖音策略4成功 (no_room): %s", web_rid)
        return result

    # 所有策略都失败：页面拿到了但解析不出状态，标 error 而非假 offline
    # （假 offline 会漏报开播、污染历史；error 在看板上可见且不触发推送）
    logger.warning("抖音所有提取策略都失败: %s", web_rid)
    return {
        "status": "error",
        "title": "获取失败: 抖音页面解析失败",
        "online": 0,
        "area": "",
        "nickname": nickname,
        "sec_uid": sec_uid,
        "time": now_str,
    }


# 快手检测说明（2026-12-28 实测）：
# 本机出口代理 IP 对 live.kuaishou.com/u/{id} 房间页是 IP 级风控：
# 首页正常、房间页恒返回 errorType=请求过快（author 为空），与请求频率无关
# （间隔 45 秒单次请求仍风控；移动 UA 返回无数据的 H5 空壳；
#  liveroomDetail 接口 404；profile/public 未登录返回 result=2 降级空数据，
#  living 恒 false 不可信）。降频只能避免加重，不能解除。
# 可靠解法是带登录 Cookie 请求：把浏览器登录快手后的 Cookie 放到
# 环境变量 KUAISHOU_COOKIE，或 deploy/kuaishou_cookie.txt（权限 600，
# 内容为整串 Cookie，如 kuaishou.live.web_st=...; userId=...; did=...）。
# 配置后 SSR 与 profile/public 兜底都会带上。未配置时如实标 error，绝不假 offline。
_KS_OPENER = None
_KS_COOKIE = None


def _kuaishou_cookie() -> str:
    global _KS_COOKIE
    if _KS_COOKIE is None:
        _KS_COOKIE = (os.environ.get("KUAISHOU_COOKIE") or "").strip()
        if not _KS_COOKIE:
            p = os.path.join(REPO_DIR, "deploy", "kuaishou_cookie.txt")
            try:
                with open(p, encoding="utf-8") as f:
                    _KS_COOKIE = f.read().strip()
            except OSError:
                _KS_COOKIE = ""
    return _KS_COOKIE


def _kuaishou_headers(referer: str = "https://live.kuaishou.com/") -> Dict[str, str]:
    h = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                  "image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip",
        "Referer": referer,
        "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", '
                     '"Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Upgrade-Insecure-Requests": "1",
    }
    cookie = _kuaishou_cookie()
    if cookie:
        h["Cookie"] = cookie
    return h


def _kuaishou_opener():
    global _KS_OPENER
    if _KS_OPENER is None:
        cj = http.cookiejar.CookieJar()
        _KS_OPENER = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cj)
        )
        # 已有登录 Cookie 时无需再种匿名 did；无 Cookie 时访问首页种 did
        if not _kuaishou_cookie():
            try:
                req = urllib.request.Request(
                    "https://live.kuaishou.com/", headers=_kuaishou_headers()
                )
                with _KS_OPENER.open(req, timeout=15) as resp:
                    resp.read()
            except Exception as e:
                logger.warning("[kuaishou] 首页种 cookie 失败: %s", e)
    return _KS_OPENER


def _kuaishou_get(url: str, headers: Optional[Dict[str, str]] = None) -> str:
    req = urllib.request.Request(url, headers=headers or _kuaishou_headers())
    with _kuaishou_opener().open(req, timeout=15) as resp:
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if enc == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", errors="replace")


def _kuaishou_profile_public(rid: str, now_str: str) -> Optional[Dict[str, Any]]:
    """profile/public 兜底：仅 result=1 且 author 有真实数据时才可信。

    未登录/风控时返回 result=2、author 为空、living 恒 false，必须丢弃。
    """
    url = f"https://live.kuaishou.com/live_api/profile/public?principalId={rid}"
    headers = _kuaishou_headers(referer=f"https://live.kuaishou.com/u/{rid}")
    headers.update({"Accept": "application/json, text/plain, */*",
                    "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors"})
    try:
        d = json.loads(_kuaishou_get(url, headers))
    except Exception as e:
        logger.warning("[kuaishou] profile/public 失败 (%s): %s", rid, e)
        return None
    data = d.get("data") or {}
    if data.get("result") != 1:
        return None
    live = data.get("live") or {}
    author = live.get("author") or {}
    nickname = author.get("name") or ""
    if not nickname and not author.get("id"):
        return None
    living = bool(live.get("living") or author.get("living")
                  or live.get("playUrls"))
    return {
        "status": "live" if living else "offline",
        "title": live.get("caption") or "",
        "online": int(live.get("watchingCount") or 0),
        "area": "",
        "nickname": nickname,
        "sec_uid": "",
        "time": now_str,
    }


_KS_RELAY_CACHE = {"at": 0.0, "data": None}
KS_RELAY_URL = ("https://raw.githubusercontent.com/racheko-lab/"
                "blive-monitor-v2/main/status.json")


def _kuaishou_relay(rid: str, now_str: str) -> Optional[Dict[str, Any]]:
    """GitHub Actions 中转结果：本机 IP 被风控，借 Actions 干净 IP 检测。

    workflow 每10分钟查一次并提交 kuaishou_status.json；数据超过30分钟
    或条目本身是 error 时返回 None，交给直连兜底。
    """
    try:
        if time.time() - _KS_RELAY_CACHE["at"] > 300:
            req = urllib.request.Request(
                KS_RELAY_URL, headers={"User-Agent": DEFAULT_USER_AGENT,
                                       "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
            _KS_RELAY_CACHE["data"] = json.loads(raw.decode("utf-8"))
            _KS_RELAY_CACHE["at"] = time.time()
        data = _KS_RELAY_CACHE["data"] or {}
        updated = datetime.strptime(data.get("updated", ""),
                                    "%Y-%m-%d %H:%M:%S")
        age_min = (bjnow().replace(tzinfo=None) - updated).total_seconds() / 60
        rooms = data.get("rooms") or []
        if isinstance(rooms, dict):
            entry = rooms.get(rid)
        else:
            entry = next((r for r in rooms
                          if r.get("platform") == "kuaishou"
                          and str(r.get("id")) == str(rid)), None)
        if not entry or entry.get("status") == "error" or age_min > 30:
            if entry and age_min > 30:
                logger.warning("[kuaishou] 中转数据已过期 %.0f 分钟 (%s)",
                               age_min, rid)
            return None
        return {"status": entry["status"], "title": entry.get("title", ""),
                "online": int(entry.get("online") or 0), "area": "",
                "nickname": entry.get("nickname") or entry.get("name", ""),
                "sec_uid": "",
                "time": now_str}
    except Exception as e:
        logger.warning("[kuaishou] 中转拉取失败 (%s): %s", rid, e)
        return None


def fetch_kuaishou(rid: str) -> Dict[str, Any]:
    """快手直播间检测：优先 GitHub Actions 中转，直连 SSR 兜底。

    风控（errorType=请求过快）时不重试——重试只会加重风控；
    配置了登录 Cookie 时再用 profile/public 兜底一次。
    拿不到真实数据一律标 error，绝不假 offline。
    """
    now_str = bjnow().strftime("%Y-%m-%d %H:%M:%S")
    if os.environ.get("GITHUB_ACTIONS") != "true":
        relay = _kuaishou_relay(rid, now_str)
        if relay:
            return relay
    try:
        html = _kuaishou_get(f"https://live.kuaishou.com/u/{rid}")
    except Exception as e:
        html = ""
        last_err = str(e)
    else:
        err_m = re.search(r'"errorType":\{"type":\d+,"title":"([^"]+)"', html)
        is_living_m = re.search(r'"isLiving":(true|false)', html)
        ls_id_m = re.search(r'"liveStream":\{"id":"([^"]+)"', html)
        au_m = re.search(r'"author":\{"id":"([^"]*)","name":"([^"]*)"', html)
        cap_m = re.search(r'"liveStream":\{[^}]*?"caption":"([^"]+)"', html, re.S)
        wc_m = re.search(r'"watchingCount":"?(\d+)"?', html) or re.search(
            r'"roomCount":"?(\d+)"?', html
        )
        is_living = bool(is_living_m and is_living_m.group(1) == "true")
        live_stream_id = ls_id_m.group(1) if ls_id_m else ""
        nickname = au_m.group(2) if au_m else ""
        if is_living or live_stream_id:
            return {"status": "live",
                    "title": cap_m.group(1) if cap_m else "",
                    "online": int(wc_m.group(1)) if wc_m else 0,
                    "area": "", "nickname": nickname, "sec_uid": "",
                    "time": now_str}
        if nickname or (au_m and au_m.group(1)):
            return {"status": "offline",
                    "title": cap_m.group(1) if cap_m else "",
                    "online": 0, "area": "", "nickname": nickname,
                    "sec_uid": "", "time": now_str}
        last_err = err_m.group(1) if err_m else "快手页面无账号数据（疑似风控）"
    if _kuaishou_cookie():
        fallback = _kuaishou_profile_public(rid, now_str)
        if fallback:
            return fallback
        last_err += "（登录 Cookie 可能已过期）"
    logger.warning("快手直播检测失败 (%s): %s", rid, last_err)
    return {"status": "error", "title": f"获取失败: {last_err}", "online": 0,
            "area": "", "nickname": "", "sec_uid": "", "time": now_str}


def fetch_douyu(rid: str) -> Dict[str, Any]:
    """斗鱼直播间检测（开放平台免鉴权公开接口，匿名可用、无需 Cookie）。

    数据源：``https://open.douyucdn.cn/api/RoomApi/room/{rid}``
    映射 RoomModel → 统一 result dict（与 bili/douyin/kuaishou 形状一致）。

    异常兜底为 ``status="error"`` 而非静默 offline——斗鱼接口对「房间不存在 / 房间号
    非法」会显式报错（error=101 / HTTP 404），静默当 offline 会把失效房间伪装成
    「未开播」，既不污染历史也便于在看板上暴露。

    Args:
        rid: 斗鱼房间号（纯数字，如 ``15000``，支持靓号）。

    Returns:
        直播间状态字典 {status, title, online, area, avatar, nickname, time}。
    """
    now_str = bjnow().strftime("%Y-%m-%d %H:%M:%S")
    try:
        from backend.adapters.douyu import DouyuAdapter
        m = DouyuAdapter().fetch_room_status(rid)
        return {
            "status": "live" if m.live_status else "offline",
            "title": m.title or "",
            "online": int(m.online or 0),
            "area": m.area or "",
            "avatar": m.avatar or "",      # 主播头像（落 status.json，前端展示）
            "nickname": m.name or "",      # 主播昵称（用于刷新 rooms.json 显示名）
            "time": now_str,
        }
    except Exception as e:
        logger.warning("斗鱼直播检测失败 (%s): %s", rid, e)
        return {
            "status": "error",
            "title": f"获取失败: {str(e)}",
            "online": 0,
            "area": "",
            "avatar": "",
            "nickname": "",
            "time": now_str,
        }


# ==================== 工具函数 ====================

def _as_int(v: Any) -> int:
    """把可能是字符串/数字的值安全转 int。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0

def should_push(prev_status: Optional[str], curr_status: str) -> bool:
    """判断是否需要推送通知

    Args:
        prev_status: 之前的状态
        curr_status: 当前状态

    Returns:
        是否需要推送
    """
    if curr_status == "offline" or curr_status == "error":
        return False
    # 首次检测到、离线恢复、或上一轮检测失败（error/unknown）后恢复开播，均应触发推送。
    # 幂等由 notify_dedup（2h 冷却 + 远端同步）保证，不再靠「屏蔽 error→live」防重复，
    # 否则开播瞬间恰好一次探测失败就会永久漏推。
    if prev_status in (None, "offline", "error", "unknown") and curr_status in ("live", "replay"):
        return True
    # 从回放变为直播，需要推送
    if prev_status == "replay" and curr_status == "live":
        return True

    return False


def bili_status_on_batch_failure(prev_status: Optional[str]) -> str:
    """B站批量接口整体失败时，沿用上次已知状态；首次检测则记为 unknown。

    避免把整批房间误标为 error（既污染历史，又因 error→live 不推送而漏报恢复开播）。
    """
    return prev_status or "unknown"


def format_push_title(name: str, result: Dict[str, Any]) -> str:
    """格式化推送标题"""
    if result["status"] == "live":
        return f"🔴 {name} 开播了！"
    return f"▶️ {name} 轮播/回放中"


def format_push_desp(
    name: str, platform: str, rid: str, result: Dict[str, Any]
) -> str:
    """格式化推送内容"""
    platform_label = {"bilibili": "B站", "douyin": "抖音", "douyu": "斗鱼", "kuaishou": "快手"}.get(platform, platform)
    if platform == "bilibili":
        live_url = f"https://live.bilibili.com/{rid}"
    elif platform == "douyin":
        live_url = f"https://live.douyin.com/{rid}"
    elif platform == "douyu":
        live_url = f"https://www.douyu.com/{rid}"
    elif platform == "kuaishou":
        live_url = f"https://live.kuaishou.com/u/{rid}"
    else:
        live_url = f"https://www.douyu.com/{rid}"
    now = bjnow().strftime("%Y-%m-%d %H:%M:%S")

    lines = [
        f"## 🎬 {name} 开播了！"
        if result["status"] == "live"
        else f"## ▶️ {name} 轮播/回放中",
        "",
        f"**平台**: {platform_label}",
        f"**标题**: {result.get('title', '-')}",
    ]

    if result.get("area"):
        lines.append(f"**分区**: {result['area']}")
    if result.get("online"):
        lines.append(f"**人气**: {result['online']}")

    lines.extend(
        [
            "",
            f"👉 [进入直播间]({live_url})",
            "",
            f"---",
            f"检测时间: {now}",
        ]
    )

    return "\n".join(lines)


def render_body(s: Dict[str, Any], event: str, cfg_all: Dict[str, Any]) -> str:
    """构建单房间推送正文（desp）。

    模板优先（A4）：若 ``cfg_all['templates'][event]`` 存在，用 ``common.render_template``
    渲染模板正文（占位符 ``{name}{title}{platform}{time}{url}``）；否则降级为
    ``format_push_desp``（legacy 路径，与改造前逐字节一致）。

    Args:
        s: newly_live 中的单房间记录（含 name/platform/rid/result/tags）。
        event: 事件类型（如 ``"live_on"``）。
        cfg_all: BLIVE_CONFIG 完整 dict（用于读取 templates）。

    Returns:
        渲染后的正文字符串。
    """
    tpl = (cfg_all.get("templates") or {}).get(event)
    if tpl:
        platform = s.get("platform", "bilibili")
        rid = s.get("rid", "")
        if platform == "bilibili":
            url = f"https://live.bilibili.com/{rid}"
        elif platform == "douyin":
            url = f"https://live.douyin.com/{rid}"
        elif platform == "douyu":
            url = f"https://www.douyu.com/{rid}"
        elif platform == "kuaishou":
            url = f"https://live.kuaishou.com/u/{rid}"
        else:
            url = f"https://www.douyu.com/{rid}"
        tpl_ctx = {
            "name": s["name"],
            "title": s["result"].get("title", ""),
            "platform": platform,
            "time": bjnow().strftime("%Y-%m-%d %H:%M:%S"),
            "url": url,
        }
        return common.render_template(tpl, tpl_ctx)
    return format_push_desp(s["name"], s["platform"], s["rid"], s["result"])


# ==================== 直播时长计算 ====================

def calculate_duration(start_str: str, now_dt: datetime) -> str:
    """计算直播时长

    Args:
        start_str: 开始时间字符串 "%Y-%m-%d %H:%M:%S"
        now_dt: 当前时间

    Returns:
        格式化的时长字符串，如 "1h30min" 或 "45min"
    """
    try:
        start_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
        secs = int((now_dt - start_dt).total_seconds())
        if secs < 0:
            return ""
        h, m = divmod(secs, 3600)
        m, _ = divmod(m, 60)
        return f"{h}h{m}min" if h > 0 else f"{m}min"
    except (ValueError, TypeError):
        return ""


def _parse_ts(s: Optional[str]) -> Optional[datetime]:
    """解析 "%Y-%m-%d %H:%M:%S"，失败返回 None（旧数据/空值兼容）。"""
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


# 单次直播时长的可信上限（秒）。超过则说明 live_start 极旧（状态丢失/停摆后残留），
# 宁可不显示时长，也不要把「37小时50分钟」这种荒谬值推给用户。
MAX_PLAUSIBLE_DURATION_SECONDS = 24 * 3600


def settle_live_duration(t: Dict[str, Any], live_start_str: str, now: datetime) -> str:
    """结算一次直播的时长（下播时调用），返回 "1h30min" 形式；不可信时返回 ""。

    为什么不用 now 直接减 live_start
    --------------------------------
    下播是在两次检测之间发生的，脚本只在下一轮才发现。若直接用「发现时刻」减
    live_start，那么 CI 停摆 / 状态文件丢失造成的空档会被**全部计入**直播时长
    ——实测推过「本次直播时长: 37小时50分钟」（2026-10-06，B站 22230707），
    其中绝大部分是监控停摆的空档，而非真实直播时长。

    因此以「最后一次确认在线的时刻」（``live_last_seen``，每轮检测到 live 时刷新）
    作为结束参考：它才是被观测证据支持的下界。停摆空档不计入。
    """
    start_dt = _parse_ts(live_start_str)
    end_dt = _parse_ts(t.get("live_last_seen")) or now
    if start_dt is None:
        return ""
    secs = int((end_dt - start_dt).total_seconds())
    if secs < 0:
        return ""
    if secs > MAX_PLAUSIBLE_DURATION_SECONDS:
        logger.warning(
            "直播时长 %ds 超过可信上限（live_start=%s, last_seen=%s），判定为状态残留，不输出时长",
            secs, live_start_str, t.get("live_last_seen"),
        )
        return ""
    h, m = divmod(secs, 3600)
    m, _ = divmod(m, 60)
    return f"{h}h{m}min" if h > 0 else f"{m}min"


# ==================== 主逻辑 ====================

def main() -> None:
    """主函数"""
    cfg = load_config()
    rooms = cfg.get("rooms", [])
    push_cfg = cfg.get("push_cfg", {})
    # 完整配置：多通道路由 / 模板渲染（A2/A4）；legacy 单通道下等价于仅含 push 段
    cfg_all = cfg.get("cfg_all", {})
    # A3 静默（仅用于推送前拦截；不影响状态抓取）
    silence_cfg = cfg.get("silence", {})

    if not rooms:
        logger.info("没有配置监控房间")
        return

    # 加载之前的状态
    prev_state: Dict[str, str] = load_json_file(STATE_FILE, {})
    tracking: Dict[str, Dict[str, Any]] = load_json_file(TRACKING_FILE, {})

    # 加载上一次写入 status.json 的完整房间信息，用于在 B站批量接口整体失败时
    # 继承 title/online/area，避免看板在故障期间把房间信息清空。
    prev_status_full: Dict[str, Dict[str, Any]] = {}
    _prev_doc = load_json_file(STATUS_FILE, {})
    for _it in _prev_doc.get("rooms", []) or []:
        _pk = f"{_it.get('platform', 'bilibili')}_{_it.get('id', '')}"
        prev_status_full[_pk] = _it

    new_state: Dict[str, str] = {}
    status_list: List[Dict[str, Any]] = []
    log_entries: List[Dict[str, Any]] = []
    newly_live: List[Dict[str, Any]] = []

    now = bjnow()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    logger.info("开始检测 %d 个房间...", len(rooms))

    # 推送前从远端拉取最新去重账本并合并，吸收并发 run 重叠导致的重复推送
    # （根因/修复见 notify_dedup 模块 docstring；push_to_remote 已保证 record 后立即回写）
    dedup_sync_from_remote()
    # P0 补投：先处理此前因静默 / 推送故障未能投递的开播事件
    pending_stats = pending_push.flush(cfg_all=cfg_all, silence_cfg=silence_cfg, now=now)
    if any(pending_stats.values()):
        logger.info("待投递队列补投结果: %s", pending_stats)

    # Step 1: 批量查询所有 B站房间
    bili_rooms = [(r, i) for i, r in enumerate(rooms) if r.get("platform", "bilibili") == "bilibili"]
    bili_data: Dict[str, Dict[str, Any]] = {}

    bili_batch_failed = False
    if bili_rooms:
        try:
            bili_ids = [r["id"] for r, _ in bili_rooms]
            bili_data = fetch_bilibili_batch(bili_ids)
            logger.info("B站批量查询成功，获取 %d 个房间数据", len(bili_data))
        except Exception as e:
            logger.error("B站批量查询失败: %s", e)
            bili_batch_failed = True

    # Step 2: 逐个检测所有房间
    for room in rooms:
        platform = room.get("platform", "bilibili")
        rid = room.get("id", "")
        name = room.get("name", f"{platform}-{rid}")
        key = f"{platform}_{rid}"
        # B3 批量启停：enabled===false 的房间完全跳过检测（看板保留上次状态）
        if not room_enabled(room):
            logger.info("[%s] 已暂停（enabled=false），跳过检测", name)
            continue
        push_result: Optional[str] = None

        # 获取当前状态
        try:
            if platform == "bilibili":
                d = bili_data.get(str(rid))
                if not d:
                    if bili_batch_failed:
                        # 批量接口整体失败：沿用上次已知状态，不误标为 error
                        # （避免污染历史；且 error→live 不推送会漏报恢复开播）
                        prev = prev_state.get(key)
                        prev_full = prev_status_full.get(key, {})
                        logger.warning("[%s] B站批量查询失败，沿用上次状态: %s", name, prev)
                        result = {
                            "status": bili_status_on_batch_failure(prev),
                            "title": prev_full.get("title", ""),
                            "online": prev_full.get("online", 0),
                            "area": prev_full.get("area", ""),
                        }
                    else:
                        raise Exception(f"批量接口未返回房间 {rid} 的数据")
                else:
                    status_code = d.get("live_status", 0)
                    result = {
                        "status": BILIBILI_STATUS_MAP.get(status_code, "unknown"),
                        "title": d.get("title", ""),
                        "online": d.get("online", 0),
                        "area": (
                            f"{d.get('parent_area_name', '')}·{d.get('area_name', '')}".strip("·")
                            or ""
                        ),
                    }
            elif platform == "douyin":
                result = fetch_douyin(rid)
            elif platform == "douyu":
                result = fetch_douyu(rid)
            elif platform == "kuaishou":
                result = fetch_kuaishou(rid)
            else:
                logger.warning("[%s] 未知平台，跳过检测: %s", name, platform)
                result = {"status": "error", "title": f"未知平台: {platform}",
                          "online": 0, "area": "", "time": now_str}

        except Exception as e:
            logger.warning("[%s] 检测失败: %s", name, e)
            result = {
                "status": "error",
                "title": str(e),
                "online": 0,
                "area": "",
                "time": now_str,
            }
            push_result = "error"

        # 显示名称处理
        display_name = name
        if platform == "douyin" and result.get("nickname") and result["nickname"] != name:
            display_name = result["nickname"]
        elif platform in ("douyu", "kuaishou") and result.get("nickname") and result["nickname"] != name:
            display_name = result["nickname"]

        logger.info(
            "  [%s] %s - %s",
            display_name,
            result["status"],
            result.get("title", "")[:30],
        )

        # 更新状态
        new_state[key] = result["status"]

        # 开播追踪
        t = tracking.get(key, {})
        last_live = t.get("last_live", "")
        live_start_str = t.get("live_start", "")
        live_duration = ""

        if result["status"] == "live":
            if not live_start_str:
                live_start_str = now_str
            else:
                live_duration = calculate_duration(live_start_str, now)
            t["live_last_seen"] = now_str
        elif live_start_str:
            # 刚下播，记录上次直播信息
            last_live = live_start_str
            t["last_duration"] = settle_live_duration(t, live_start_str, now)
            live_start_str = ""
            t.pop("live_last_seen", None)

        t["last_live"] = last_live
        t["live_start"] = live_start_str
        if live_duration:
            t["live_duration"] = live_duration
        if platform == "douyin" and result.get("sec_uid"):
            t["sec_uid"] = result["sec_uid"]
        tracking[key] = t

        # 构建状态列表项
        status_item = {
            "platform": platform,
            "id": rid,
            "name": display_name,
            "status": result["status"],
            "title": result.get("title", ""),
            "online": result.get("online", 0),
            "area": result.get("area", ""),
            "time": result.get("time", now_str),
            "sec_uid": result.get("sec_uid", ""),
            "last_live": last_live,
            "live_duration": live_duration,
        }
        status_list.append(status_item)

        # 状态变化检测
        prev_status = prev_state.get(key)
        changed = prev_status is not None and prev_status != result["status"]

        if should_push(prev_status, result["status"]):
            dkey = f"live:{key}"
            if dedup_should_notify(dkey):
                newly_live.append(
                    {
                        "name": display_name,
                        "platform": platform,
                        "rid": rid,
                        "result": result,
                        # 携带房间主 tag（A2 路由维度；无则 None，与 resolve_channel 标量匹配一致）
                        "tags": room.get("tags"),
                    }
                )
                push_result = "queued"
            else:
                # 冷却期内已推送过（闪烁 / 状态文件短暂丢失后的重复首检），跳过
                logger.info(
                    "[%s] 去重跳过：开播通知 %s 在冷却期内已发送", display_name, dkey
                )
                push_result = "deduped"

        # 记录日志
        entry_type = type_from_status(result["status"])
        log_entries.append(
            {
                "time": now_str,
                "name": display_name,
                "platform": platform,
                "status": result["status"],
                "title": result.get("title", ""),
                "changed": changed,
                "prev": prev_status if changed else None,
                "push": push_result,
                # 新增 rid：取值为房间 id，用于级联清理时精确匹配孤儿（向后兼容：前端忽略未知字段）
                "rid": rid,
                # 统一日志模型（日志模块功能性重写）：type 区分事件类型、level 由 type 推导、
                # account == rid 供按账号视图聚合。
                "type": entry_type,
                "level": level_from_type(entry_type),
                "detail": "",
                "account": rid,
            }
        )

        # 顺序访问：账号之间间隔 2.5 秒，避免短时间密集请求触发平台风控
        # （本循环本来就是逐个串行检测，无并发；B站走批量接口不逐个请求）
        if platform == "kuaishou":
            # 快手对本机出口 IP 风控敏感：账号间拉长到 15 秒，避免突发请求
            time.sleep(15)
        elif platform in ("douyin", "douyu"):
            time.sleep(2.5)

    # Step 3: 合并推送（多通道分组投递：按通道路由聚合；同通道房间合为一条消息）
    # 预建 queued 日志条目索引（platform_rid -> [log_entry]），静默/推送分支共用
    queued_index: Dict[str, List[Dict[str, Any]]] = {}
    for le in log_entries:
        if le.get("push") == "queued":
            queued_index.setdefault(
                f"{le.get('platform')}_{le.get('rid')}", []
            ).append(le)

    def _queue_for_retry(items: List[Dict[str, Any]], title=None, desp=None, push_result="pushed_fail") -> None:
        """未能即时投递的开播事件入队，下一轮由 pending_push.flush 幂等补投。"""
        for s in items:
            t = title if title is not None else format_push_title(s["name"], s["result"])
            d = desp if desp is not None else render_body(s, "live_on", cfg_all)
            room_ctx = {
                "platform": s.get("platform", "bilibili"),
                "tag": (s.get("tags") or [None])[0] if s.get("tags") else None,
                "event": "live_on",
            }
            pending_push.enqueue({
                "key": f"live:{s['platform']}_{s['rid']}",
                "platform": s["platform"],
                "rid": s["rid"],
                "name": s["name"],
                "ctx": room_ctx,
                "title": t,
                "desp": d,
            })
            for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                if le.get("push") == "queued":
                    le["push"] = push_result

    # A3 静默时段：推送前拦截，但事件必须入队，静默结束后补投（旧实现永久漏推）
    if should_skip_by_silence(now, silence_cfg):
        logger.info("当前处于静默时段，暂缓推送（事件已入队待补投，看板不受影响）")
        _queue_for_retry(newly_live, push_result="silenced")
    elif newly_live:
        try:
            # ---- 分组：按路由选通道；同通道房间归一组（路由确定性：每房间单通道）----
            groups: Dict[str, Dict[str, Any]] = {}

            for s in newly_live:
                room_ctx = {
                    "platform": s.get("platform", "bilibili"),
                    "tag": (s.get("tags") or [None])[0] if s.get("tags") else None,
                    "event": "live_on",
                }
                ch = common.resolve_channel(cfg_all, room_ctx)
                gid = ch.get("id") or "default"
                g = groups.setdefault(gid, {"rooms": [], "ctx": room_ctx, "pcfg": None})
                g["rooms"].append(s)
                if g["pcfg"] is None:
                    g["pcfg"] = channel_to_push_cfg(ch)

            for gid, g in groups.items():
                group_rooms = g["rooms"]
                group_ctx = g["ctx"]
                pcfg = g["pcfg"]

                # 未配置通道：等价 legacy 无 push 分支（info 跳过 + no_sendkey，不刷 error）
                if not pcfg or not pcfg.get("type"):
                    logger.info(
                        "%d 个房间状态变化，但未配置推送渠道", len(group_rooms)
                    )
                    for s in group_rooms:
                        for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                            le["push"] = "no_sendkey"
                    continue

                # ---- 构建分组 title / desp（模板正文可选，legacy 路径逐字节一致）----
                if len(group_rooms) == 1:
                    s = group_rooms[0]
                    title = format_push_title(s["name"], s["result"])
                    desp = render_body(s, "live_on", cfg_all)
                else:
                    names = "、".join(s["name"] for s in group_rooms)
                    title = f"🔴 {len(group_rooms)}位主播开播：{names}"
                    desp = "\n\n---\n\n".join(
                        render_body(s, "live_on", cfg_all) for s in group_rooms
                    )

                res = dispatch_event(cfg_all, group_ctx, title, desp)
                channel = (pcfg.get("type") or "unknown").lower()
                logger.info("推送%s: %s", "成功" if res.ok else "失败", title)

                if res.ok:
                    # 推送成功后才记录去重（失败则不标记，下一轮可补推；房间级去重不变）
                    for s in group_rooms:
                        dedup_record(f"live:{s['platform']}_{s['rid']}")
                        for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                            le["push"] = "pushed_ok"
                elif res.last_error == "config: empty push_cfg":
                    # 兜底（分组短路已覆盖）：仍标记未配置，不刷 error
                    for s in group_rooms:
                        for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                            le["push"] = "no_sendkey"
                else:
                    # 失败：写 error 级统一日志事件（含渠道+原因），下一轮 CI 可补推。
                    # runtime.log 经 logger.error 始终落盘（不受 30min 节流）；
                    # 注入 log_entries 的 error 事件会经 dedupe_by_throttle 落 history.json（受节流防刷屏）。
                    primary = group_rooms[0]
                    last_err = (res.last_error or "未知错误")[:200]
                    logger.error(
                        "通知推送失败 channel=%s attempts=%d last_error=%s: %s",
                        channel, res.attempts, res.last_error, title,
                    )
                    log_entries.append(
                        {
                            "time": now_str,
                            "name": primary["name"],
                            "platform": primary["platform"],
                            "status": "error",
                            "title": title,
                            "changed": False,
                            "prev": None,
                            "push": "pushed_fail",
                            "rid": primary["rid"],
                            "type": "error",
                            "level": "error",
                            "detail": f"通知发送失败（{channel}）：{last_err}",
                            "account": primary["rid"],
                        }
                    )
                    # 交付失败：整组入队，下一轮由 pending_push.flush 幂等补投
                    _queue_for_retry(group_rooms, title=title, desp=desp, push_result="pushed_fail")
        except Exception as e:
            logger.error("推送异常: %s", e)
            _queue_for_retry(newly_live, push_result="push_error")

    # 保存状态文件
    save_json_file(STATE_FILE, new_state)
    save_json_file(
        STATUS_FILE,
        {"updated": now_str, "rooms": status_list},
    )
    save_json_file(TRACKING_FILE, tracking)

    # 固化阶段：级联清理 history 孤儿（重读磁盘 rooms.json 构造 active_keys，避免与前端增删竞态）
    # 重新从磁盘读取最新 rooms.json（本轮期间前端可能已增删房间），绝不用启动内存副本
    rooms_now = load_json_file(ROOMS_FILE, []) or []
    active_keys = {
        f"{r.get('platform', 'bilibili')}|{r.get('id', '')}"
        for r in rooms_now
        if r.get("id")
    }

    # 错误类（type=error）事件经节流去重：同 rid+type 30min 内不重复写，防刷屏
    log_entries = dedupe_by_throttle(log_entries, now, history_path=HISTORY_FILE)

    # 追加本轮条目（每条已带 rid/type），保留最近 HISTORY_MAX 条（统一上限，单一来源）
    append_history(HISTORY_FILE, log_entries, HISTORY_MAX)

    # 读取刚写入的 history，按 active_keys 裁掉已删房间的孤儿记录，再原子写回
    history = load_history(HISTORY_FILE)
    history = state_prune.prune_history_orphans(history, active_keys)
    save_json_file(HISTORY_FILE, history)

    # 裁剪去重账本（丢弃过期 live: key，post: key 永久保留）
    try:
        dedup_prune()
    except Exception as e:
        logger.warning("裁剪去重账本失败（不影响主流程）: %s", e)

    logger.info("检测完成，状态已更新")


def _event_content_hash(channel_id: str, event_type: str, content: str) -> str:
    """推送内容指纹：``hash(channel_id|event_type|content)``（供 notify_log 去重审计）。"""
    import hashlib

    raw = f"{channel_id}|{event_type}|{content}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _room_model_to_result(model, now_str: str) -> Dict[str, Any]:
    """把适配器归一化 ``RoomModel`` 映射回 ``run_live_check`` 内部使用的 result dict。

    live_status 为 BOOL，经 ``extra['status_str']``（若存在，如 bilibili 的
    live/offline/replay）映射为字符串；否则退化为 "live"/"offline"。其余字段逐一对齐。
    """
    status_str = model.extra.get("status_str")
    if not status_str:
        status_str = "live" if model.live_status else "offline"
    return {
        "status": status_str,
        "title": model.title,
        "online": model.online,
        "area": model.area,
        "sec_uid": model.extra.get("sec_uid", ""),
        "nickname": model.name,
        "time": now_str,
        "url": model.url,
        "cover": model.cover,
    }


def run_live_check(*, cfg_all: Dict[str, Any], persist: Any, now: Optional[datetime] = None,
                   adapters: Any = None) -> None:
    """后端驱动的直播检测编排（不写 JSON，全部经 ``persist`` 落库）。

    复用本模块纯函数（fetch_bilibili_batch / fetch_douyin / should_push /
    format_push_* / render_body / calculate_duration）与 common / push_utils 的
    路由/模板/推送逻辑（一字不改）；编排逻辑与原 ``main()`` 等价，但「写 state.json /
    status.json / history.json」改为调用 ``persist`` 回调：

        persist.list_rooms()                         -> [{platform,external_id,name,enabled,tags,meta}]
        persist.get_prev_status(platform, rid)       -> str|None（上一轮 live_status）
        persist.get_tracking(platform, rid)          -> dict（meta 基线）
        persist.set_room_status(..., status_item, meta_update) -> 写 Room 状态列+基线
        persist.append_event(entry)                  -> 写 events_history（返回是否写入）
        persist.dedup_should_notify(key, cooldown)   -> bool
        persist.dedup_record(key)                    -> 标记去重（仅推送成功后）
        persist.notify_log(channel_id, event_type, content_hash, status) -> 写通知账本

    Args:
        cfg_all: BLIVE_CONFIG 完整 dict（参与多通道路由/模板/静默判定）。
        persist: 后端持久化门面（见 backend/jobs/live_check.LivePersist）。
        now: 可注入当前北京时间（测试用）；缺省 ``bjnow()``。
    """
    if now is None:
        now = bjnow()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    silence_cfg = (cfg_all or {}).get("silence") or {}

    rooms = persist.list_rooms() or []
    if not rooms:
        logger.info("[run_live_check] 没有配置监控房间")
        return

    # 适配器注册表（阶段三 T03）：缺省从 cfg_all['platforms'] + 内置 bilibili/douyin 构建。
    # 编排层由此「遍历注册表」而非按平台 if/else 内联分支。
    if adapters is None:
        from backend.adapters import AdapterRegistry

        adapters = AdapterRegistry.from_config(cfg_all or {})

    # 上一轮状态 & 基线（本轮更新前读取）
    prev_state = {
        f"{r['platform']}_{r['external_id']}": persist.get_prev_status(r["platform"], r["external_id"])
        for r in rooms
    }
    tracking = {
        f"{r['platform']}_{r['external_id']}": dict(persist.get_tracking(r["platform"], r["external_id"]) or {})
        for r in rooms
    }

    # Step 1: B站批量预取（经 BilibiliAdapter.fetch_room_status_batch，保留批量效率；
    # 内置 pure function fetch_bilibili_batch 仍被适配器内部调用，既有 monkeypatch 测试继续生效）。
    bili_adapter = adapters.get("bilibili") if adapters else None
    bili_cache: Dict[str, Any] = {}
    bili_batch_failed = False
    bili_rooms = [(r, i) for i, r in enumerate(rooms) if r.get("platform", "bilibili") == "bilibili"]
    if bili_rooms and bili_adapter is not None and hasattr(bili_adapter, "fetch_room_status_batch"):
        try:
            bili_ids = [str(r["external_id"]) for r, _ in bili_rooms]
            bili_cache = bili_adapter.fetch_room_status_batch(bili_ids)
            logger.info("B站批量查询成功，获取 %d 个房间数据", len(bili_cache))
        except Exception as e:  # noqa: BLE001
            logger.error("B站批量查询失败: %s", e)
            bili_batch_failed = True

    log_entries: List[Dict[str, Any]] = []
    newly_live: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []

    for room in rooms:
        platform = room.get("platform", "bilibili")
        rid = str(room.get("external_id", ""))
        name = room.get("name", f"{platform}-{rid}")
        key = f"{platform}_{rid}"
        if not room_enabled(room):
            logger.info("[%s] 已暂停（enabled=false），跳过检测", name)
            continue
        push_result: Optional[str] = None

        try:
            adapter = adapters.get(platform) if adapters else None
            if adapter is None or not getattr(adapter, "supports_live", True):
                logger.warning("[%s] 未知/不支持直播的平台，跳过检测: %s", name, platform)
                result = {"status": "offline", "title": "", "online": 0, "time": now_str}
            elif platform == "bilibili":
                # 命中批量缓存；缺失处理沿用既有「沿用上次状态 / 报错」语义
                model = bili_cache.get(str(rid))
                if model is None:
                    if bili_batch_failed:
                        prev = prev_state.get(key)
                        logger.warning("[%s] B站批量查询失败，沿用上次状态: %s", name, prev)
                        result = {
                            "status": bili_status_on_batch_failure(prev),
                            "title": "",
                            "online": 0,
                            "area": "",
                        }
                    else:
                        raise Exception(f"批量接口未返回房间 {rid} 的数据")
                else:
                    result = _room_model_to_result(model, now_str)
            else:
                model = adapter.fetch_room_status(rid)
                result = _room_model_to_result(model, now_str)

        except Exception as e:
            logger.warning("[%s] 检测失败: %s", name, e)
            result = {
                "status": "error",
                "title": str(e),
                "online": 0,
                "area": "",
                "time": now_str,
            }
            push_result = "error"

        display_name = name
        if platform == "douyin" and result.get("nickname") and result["nickname"] != name:
            display_name = result["nickname"]
        elif platform in ("douyu", "kuaishou") and result.get("nickname") and result["nickname"] != name:
            display_name = result["nickname"]

        logger.info("  [%s] %s - %s", display_name, result["status"], result.get("title", "")[:30])

        # 开播追踪基线
        t = tracking.get(key, {})
        last_live = t.get("last_live", "")
        live_start_str = t.get("live_start", "")
        live_duration = ""
        if result["status"] == "live":
            if not live_start_str:
                live_start_str = now_str
            else:
                live_duration = calculate_duration(live_start_str, now)
            t["live_last_seen"] = now_str
        elif live_start_str:
            last_live = live_start_str
            t["last_duration"] = settle_live_duration(t, live_start_str, now)
            live_start_str = ""
            t.pop("live_last_seen", None)
        t["last_live"] = last_live
        t["live_start"] = live_start_str
        if live_duration:
            t["live_duration"] = live_duration
        if platform == "douyin" and result.get("sec_uid"):
            t["sec_uid"] = result["sec_uid"]
        tracking[key] = t

        status_item = {
            "platform": platform,
            "id": rid,
            "name": display_name,
            "status": result["status"],
            "title": result.get("title", ""),
            "online": result.get("online", 0),
            "area": result.get("area", ""),
            "time": result.get("time", now_str),
            "sec_uid": result.get("sec_uid", ""),
            "last_live": last_live,
            "live_duration": live_duration,
        }

        prev_status = prev_state.get(key)
        changed = prev_status is not None and prev_status != result["status"]

        if should_push(prev_status, result["status"]):
            dkey = f"live:{key}"
            if persist.dedup_should_notify(dkey):
                newly_live.append({
                    "name": display_name,
                    "platform": platform,
                    "rid": rid,
                    "result": result,
                    "tags": room.get("tags"),
                })
                push_result = "queued"
            else:
                logger.info("[%s] 去重跳过：开播通知 %s 在冷却期内已发送", display_name, dkey)
                push_result = "deduped"

        entry_type = type_from_status(result["status"])
        entry = {
            "time": now_str,
            "name": display_name,
            "platform": platform,
            "status": result["status"],
            "title": result.get("title", ""),
            "changed": changed,
            "prev": prev_status if changed else None,
            "push": push_result,
            "rid": rid,
            "type": entry_type,
            "level": level_from_type(entry_type),
            "detail": "",
            "account": rid,
        }
        log_entries.append(entry)
        rows.append({
            "platform": platform,
            "rid": rid,
            "name": display_name,
            "result": result,
            "status_item": status_item,
            "meta": t,
            "entry": entry,
        })

    # Step 3: 合并推送（多通道分组投递）
    if should_skip_by_silence(now, silence_cfg):
        logger.info("当前处于静默时段，暂缓推送（状态已正常抓取，看板不受影响）")
        for le in log_entries:
            if le["push"] == "queued":
                le["push"] = "silenced"
    elif newly_live:
        try:
            groups: Dict[str, Dict[str, Any]] = {}
            queued_index: Dict[str, List[Dict[str, Any]]] = {}
            for le in log_entries:
                if le.get("push") == "queued":
                    queued_index.setdefault(f"{le.get('platform')}_{le.get('rid')}", []).append(le)

            for s in newly_live:
                room_ctx = {
                    "platform": s.get("platform", "bilibili"),
                    "tag": (s.get("tags") or [None])[0] if s.get("tags") else None,
                    "event": "live_on",
                }
                ch = common.resolve_channel(cfg_all or {}, room_ctx)
                gid = ch.get("id") or "default"
                g = groups.setdefault(gid, {"rooms": [], "ctx": room_ctx, "pcfg": None})
                g["rooms"].append(s)
                if g["pcfg"] is None:
                    g["pcfg"] = channel_to_push_cfg(ch)

            for gid, g in groups.items():
                group_rooms = g["rooms"]
                group_ctx = g["ctx"]
                pcfg = g["pcfg"]
                if not pcfg or not pcfg.get("type"):
                    logger.info("%d 个房间状态变化，但未配置推送渠道", len(group_rooms))
                    for s in group_rooms:
                        for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                            le["push"] = "no_sendkey"
                    continue

                if len(group_rooms) == 1:
                    s = group_rooms[0]
                    title = format_push_title(s["name"], s["result"])
                    desp = render_body(s, "live_on", cfg_all or {})
                else:
                    names = "、".join(s["name"] for s in group_rooms)
                    title = f"🔴 {len(group_rooms)}位主播开播：{names}"
                    desp = "\n\n---\n\n".join(render_body(s, "live_on", cfg_all or {}) for s in group_rooms)

                res = dispatch_event(cfg_all or {}, group_ctx, title, desp)
                channel = (pcfg.get("type") or "unknown").lower()
                logger.info("推送%s: %s", "成功" if res.ok else "失败", title)
                content_hash = _event_content_hash(channel, "live_on", title + desp)

                if res.ok:
                    for s in group_rooms:
                        persist.dedup_record(f"live:{s['platform']}_{s['rid']}")
                        for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                            le["push"] = "pushed_ok"
                    persist.notify_log(channel_id=channel, event_type="live_on",
                                       content_hash=content_hash, status="ok")
                elif res.last_error == "config: empty push_cfg":
                    for s in group_rooms:
                        for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                            le["push"] = "no_sendkey"
                else:
                    primary = group_rooms[0]
                    last_err = (res.last_error or "未知错误")[:200]
                    logger.error("通知推送失败 channel=%s attempts=%d last_error=%s: %s",
                                 channel, res.attempts, res.last_error, title)
                    log_entries.append({
                        "time": now_str,
                        "name": primary["name"],
                        "platform": primary["platform"],
                        "status": "error",
                        "title": title,
                        "changed": False,
                        "prev": None,
                        "push": "pushed_fail",
                        "rid": primary["rid"],
                        "type": "error",
                        "level": "error",
                        "detail": f"通知发送失败（{channel}）：{last_err}",
                        "account": primary["rid"],
                    })
                    persist.notify_log(channel_id=channel, event_type="live_on",
                                       content_hash=content_hash, status="fail")
                    for s in group_rooms:
                        for le in queued_index.get(f"{s['platform']}_{s['rid']}", []):
                            le["push"] = "pushed_fail"
        except Exception as e:
            logger.error("推送异常: %s", e)
            for le in log_entries:
                if le["push"] == "queued":
                    le["push"] = "push_error"

    # 落库：状态列 + 基线 + 事件
    for row in rows:
        persist.set_room_status(
            platform=row["platform"],
            external_id=row["rid"],
            kind="live",
            name=row["name"],
            result=row["result"],
            meta_update=row["meta"],
            now_str=now_str,
            status_item=row["status_item"],
        )
    for entry in log_entries:
        persist.append_event(entry)

    logger.info("[run_live_check] 检测完成")


if __name__ == "__main__":
    main()
