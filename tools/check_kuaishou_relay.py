#!/usr/bin/env python3
"""快手中转检测：在 GitHub Actions（干净出口 IP）上查快手直播状态。

本机监控服务器的出口 IP 被快手风控，匿名查不到房间页；GitHub Actions
的 IP 没被标记。本脚本只查 kuaishou_accounts.json 里的账号，结果写
kuaishou_status.json 并由 workflow 提交回仓库，本机监控拉取该文件。
仅用标准库。拿不到真实数据标 error，绝不假 offline。
"""
import gzip
import http.cookiejar
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BJ = timezone(timedelta(hours=8))

_opener = None


def opener():
    global _opener
    if _opener is None:
        _opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        try:
            get("https://live.kuaishou.com/")
        except Exception as e:
            print("homepage warmup failed:", e)
    return _opener


def get(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": "gzip",
        "Referer": "https://live.kuaishou.com/",
    })
    with opener().open(req, timeout=20) as resp:
        raw = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip" \
                or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", errors="replace")


def check(rid):
    now = datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        html = get(f"https://live.kuaishou.com/u/{rid}")
    except Exception as e:
        return {"status": "error", "title": f"获取失败: {e}", "online": 0,
                "nickname": "", "time": now}
    err = re.search(r'"errorType":\{"type":\d+,"title":"([^"]+)"', html)
    living = re.search(r'"isLiving":(true|false)', html)
    ls = re.search(r'"liveStream":\{"id":"([^"]+)"', html)
    au = re.search(r'"author":\{"id":"([^"]*)","name":"([^"]*)"', html)
    cap = re.search(r'"liveStream":\{[^}]*?"caption":"([^"]+)"', html, re.S)
    wc = re.search(r'"watchingCount":"?(\d+)"?', html) or \
        re.search(r'"roomCount":"?(\d+)"?', html)
    nickname = au.group(2) if au else ""
    if (living and living.group(1) == "true") or ls:
        return {"status": "live", "title": cap.group(1) if cap else "",
                "online": int(wc.group(1)) if wc else 0,
                "nickname": nickname, "time": now}
    if nickname or (au and au.group(1)):
        return {"status": "offline", "title": cap.group(1) if cap else "",
                "online": 0, "nickname": nickname, "time": now}
    msg = err.group(1) if err else "快手页面无账号数据（疑似风控）"
    return {"status": "error", "title": f"获取失败: {msg}", "online": 0,
            "nickname": "", "time": now}


def main():
    with open(os.path.join(ROOT, "kuaishou_accounts.json"),
              encoding="utf-8") as f:
        accounts = json.load(f)
    rooms = {}
    for i, a in enumerate(accounts):
        if i:
            time.sleep(5)
        r = check(a["id"])
        r.update({"platform": "kuaishou", "id": a["id"],
                  "name": a.get("name", a["id"])})
        rooms[a["id"]] = r
        print(a["id"], r["status"], r["nickname"])
    out = {"updated": datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S"),
           "rooms": rooms}
    with open(os.path.join(ROOT, "kuaishou_status.json"), "w",
              encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
