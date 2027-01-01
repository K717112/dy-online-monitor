#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音好友在线状态监控（Windows 本地版 / 不需要常驻浏览器）

原理（来自 abduallahkhan981-ai/douyin-online-loon 和 xxvcc/douyin-presence-monitor）：
  1. 用登录态 Cookie（sessionid）调用
     POST https://www.douyin.com/aweme/v1/web/im/user/active/status/?aid=6383
     body: source=heartbeat&sec_user_ids=[...]
     返回每个 sec_uid 的 last_active_time；
     60 秒内命中 + online_hold_seconds（默认 200s）容忍 + 下线时间回填。
  2. 好友列表默认从你抓取的一次 spotlight/relation 请求模板里重放得到（含签名参数）。
     也可以不用模板，直接在 config.json 的 targets 里填 {name, sec_uid}。

只依赖 Python 标准库（3.11+）。
"""

from __future__ import annotations

import argparse
import csv
import getpass
import hmac
import http.server
import json
import os
import re
import secrets
import shlex
import sqlite3
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error, parse, request

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CAPTURES = ROOT / "captures"
CONFIG_PATH = ROOT / "config.json"

DATA.mkdir(exist_ok=True)
CAPTURES.mkdir(exist_ok=True)

TEMPLATES_PATH = DATA / "templates.json"
SESSIONID_PATH = DATA / "sessionid.txt"
FRIENDS_PATH = DATA / "friends.json"
STATE_PATH = DATA / "state.json"
CSV_PATH = DATA / "DouyinOnline.csv"
DB_PATH = DATA / "monitor.db"
DASHBOARD_PATH = DATA / "dashboard.json"
ASSETS_DIR = ROOT / "assets"
ICON_PATHS = ("/apple-touch-icon.png", "/icon-192.png", "/icon-512.png")

BJT = timezone(timedelta(hours=8))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
ACTIVE_API = "https://www.douyin.com/aweme/v1/web/im/user/active/status/?aid=6383"
FRIEND_API = "https://www.douyin.com/aweme/v1/web/im/spotlight/relation/?aid=6383&count=100"
SELF_API = "https://www.douyin.com/aweme/v1/web/user/profile/self/?aid=6383"

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "dashboard_password": "",
    "interval_seconds": 60,
    "online_window_seconds": 60,
    "online_hold_seconds": 200,
    "friends_refresh_minutes": 30,
    "use_auto_friends": True,
    "port": 18990,
    "targets": [],
    "starred": [],
}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def eprint(*args):
    print(*args, file=sys.stderr)


def now_bjt_text():
    return datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default
    except Exception:
        return default


def save_json(path: Path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def get_header(headers: dict, name: str):
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def set_header(headers: dict, name: str, value: str):
    for k in list(headers or {}):
        if k.lower() == name.lower():
            del headers[k]
    headers[name] = value


def mask(s: str) -> str:
    s = str(s or "")
    if len(s) <= 8:
        return "***"
    return s[:4] + "***" + s[-4:]


def http_request(url, *, method="GET", headers=None, data=None, timeout=15):
    """返回 (status, body_text)。网络错误抛 RuntimeError。"""
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", UA)
    hdrs.pop("Content-Length", None)  # 交给 urllib 重新算
    req = request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise RuntimeError("响应超过 8MB，已放弃")
            return resp.status, raw.decode("utf-8", errors="replace")
    except error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:1000]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {body[:300]}") from None
    except Exception as exc:
        raise RuntimeError(f"网络错误: {exc}") from None


def http_json(url, **kwargs):
    status, text = http_request(url, **kwargs)
    try:
        return status, json.loads(text)
    except Exception:
        raise RuntimeError(f"响应不是 JSON (HTTP {status}): {text[:200]}") from None


def http_json_retry(url, *, retries=2, delay=2.0, **kwargs):
    """对偶发的网络错误（SSL EOF / 超时等）做几次重试，避免整轮采样被跳过。"""
    last = None
    for i in range(retries + 1):
        try:
            return http_json(url, **kwargs)
        except Exception as exc:
            last = exc
            if i < retries:
                time.sleep(delay * (i + 1))
    raise last


# --------------------------------------------------------------------------- #
# cURL 抓包解析（Edge DevTools → 网络 → 右键 → Copy → Copy as cURL (bash)）
# --------------------------------------------------------------------------- #
def _decode_ansi_c(token: str) -> str:
    """处理 Edge 生成的 $'...' 片段。"""
    if token.startswith("$") and len(token) >= 2:
        token = token[1:]
        try:
            return bytes(token, "utf-8").decode("unicode_escape")
        except Exception:
            return token
    return token


def _set_header_ci(headers: dict, k: str, v: str):
    """大小写不敏感地写 header；Cookie 做合并（保留已有键、补充新键）。"""
    k = k.strip()
    v = v.strip()
    existing_key = None
    for key in list(headers):
        if key.lower() == k.lower():
            existing_key = key
            break
    if existing_key is None:
        headers[k] = v
        return

    old = headers.pop(existing_key)
    if k.lower() == "cookie":
        pairs = {}
        for part in (old + ";" + v).split(";"):
            part = part.strip()
            if "=" in part:
                ck, cv = part.split("=", 1)
                pairs.setdefault(ck.strip(), cv.strip())
        headers["Cookie"] = "; ".join(f"{ck}={cv}" for ck, cv in pairs.items())
    else:
        headers[k] = v


def parse_curl(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"\\\r?\n", " ", text)  # bash 续行
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError as exc:
        raise RuntimeError(f"cURL 解析失败: {exc}") from None

    tokens = [_decode_ansi_c(t) for t in tokens]
    if tokens and tokens[0].lower().endswith("curl"):
        tokens = tokens[1:]

    url = None
    method = None
    headers = {}
    body = None

    i = 0
    while i < len(tokens):
        t = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if t in ("-H", "--header") and nxt is not None:
            if ":" in nxt:
                k, v = nxt.split(":", 1)
                _set_header_ci(headers, k, v)
            i += 2
            continue
        if t in ("-b", "--cookie") and nxt is not None:
            _set_header_ci(headers, "Cookie", nxt)
            i += 2
            continue
        if t in ("-A", "--user-agent") and nxt is not None:
            headers["User-Agent"] = nxt
            i += 2
            continue
        if t in ("-X", "--request") and nxt is not None:
            method = nxt.upper()
            i += 2
            continue
        if t in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode") and nxt is not None:
            body = nxt
            if method is None:
                method = "POST"
            i += 2
            continue
        if t in ("--url",) and nxt is not None:
            url = nxt
            i += 2
            continue
        if t.startswith("http://") or t.startswith("https://"):
            url = t
            i += 1
            continue
        i += 1

    if not url:
        raise RuntimeError("没有从 cURL 里找到 URL")

    return {
        "url": url,
        "method": method or "GET",
        "headers": headers,
        "body": body,
    }


def classify_url(url: str):
    if "im/user/active/status" in url:
        return "active"
    if "spotlight/relation" in url:
        return "friend"
    if "im/user/info" in url:
        return "user_info"
    return None


def extract_sessionid(cookie_header: str):
    if not cookie_header:
        return None
    m = re.search(r"(?:^|;\s*)sessionid=([0-9a-fA-F]{32})(?:;|$)", cookie_header)
    return m.group(1) if m else None


# --------------------------------------------------------------------------- #
# 配置 / 模板 / 会话
# --------------------------------------------------------------------------- #
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    data = load_json(CONFIG_PATH, None)
    if isinstance(data, dict):
        cfg.update(data)
    if not isinstance(cfg.get("targets"), list):
        cfg["targets"] = []
    return cfg


def load_templates():
    data = load_json(TEMPLATES_PATH, {})
    return data if isinstance(data, dict) else {}


def get_sessionid():
    if SESSIONID_PATH.exists():
        val = SESSIONID_PATH.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-fA-F]{32}", val):
            return val
    # 退回模板 Cookie
    for key in ("active", "friend", "user_info"):
        tpl = load_templates().get(key)
        if not tpl:
            continue
        sid = extract_sessionid(get_header(tpl.get("headers", {}), "Cookie") or "")
        if sid:
            return sid
    return None


def require_sessionid():
    sid = get_sessionid()
    if not sid:
        raise RuntimeError(
            "没有登录凭证：先运行 `python douyin_monitor.py set-session`，"
            "或抓一份带 Cookie 的 cURL 存到 captures/ 后运行 parse-curl"
        )
    return sid


def cookie_header():
    return "sessionid=" + require_sessionid()


def cmd_set_session(_args):
    v = getpass.getpass("粘贴 sessionid（不回显，32 位十六进制）: ").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", v):
        eprint("格式不对：sessionid 应该是 32 位十六进制")
        return 1
    SESSIONID_PATH.write_text(v, encoding="utf-8")
    print(f"已保存到 {SESSIONID_PATH}（{mask(v)}）")
    return 0


def cmd_parse_curl(args):
    src = Path(args.file)
    if not src.exists():
        eprint(f"文件不存在: {src}")
        return 1
    tpl = parse_curl(src.read_text(encoding="utf-8", errors="replace"))
    key = classify_url(tpl["url"])
    if not key:
        eprint("URL 不属于已知接口（需要 spotlight/relation、im/user/info 或 im/user/active/status）")
        eprint("URL 是: " + tpl["url"][:200])
        return 1

    templates = load_templates()
    templates[key] = {
        "url": tpl["url"],
        "method": tpl["method"],
        "headers": tpl["headers"],
        "body": tpl["body"],
        "captured_at": now_bjt_text(),
    }
    save_json(TEMPLATES_PATH, templates)

    cookie = get_header(tpl["headers"], "Cookie") or ""
    sid = extract_sessionid(cookie)
    if sid:
        SESSIONID_PATH.write_text(sid, encoding="utf-8")
        print(f"检测到 sessionid: {mask(sid)} → 已保存")
    else:
        print("注意：这份请求的 Cookie 里没有找到 sessionid（可能是 HttpOnly 或没带），稍后用 set-session 手动补")

    print(f"已保存模板 [{key}] {tpl['method']} {tpl['url'][:140]}…")
    return 0


# --------------------------------------------------------------------------- #
# 好友列表
# --------------------------------------------------------------------------- #
def _pick_avatar(item):
    for k in ("avatar_thumb", "avatar", "avatar_medium", "avatar_larger"):
        v = item.get(k)
        if isinstance(v, dict):
            lst = v.get("url_list") or []
            if lst:
                return lst[0]
        if isinstance(v, str):
            return v
    return ""


def extract_friend_items(obj):
    if isinstance(obj, list):
        return obj
    if not isinstance(obj, dict):
        return []
    for key in ("followings", "data", "list", "users", "friends", "followers"):
        v = obj.get(key)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            for k2 in ("followings", "list", "users", "data", "friends"):
                if isinstance(v.get(k2), list):
                    return v[k2]
    return []


def normalize_friends(items):
    out = []
    seen = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        sec = it.get("sec_uid") or it.get("sec_user_id")
        if not sec or sec in seen:
            continue
        seen.add(sec)
        out.append(
            {
                "sec_uid": sec,
                "nickname": it.get("nickname") or it.get("nick_name") or sec[:10],
                "avatar": _pick_avatar(it),
                "social_relation_type": int(it.get("social_relation_type") or 0),
                "follow_status": int(it.get("follow_status") or 0),
                "follower_status": int(it.get("follower_status") or 0),
            }
        )
    return out


def _fetch_friend_list_direct():
    """只用 sessionid 直接调 spotlight/relation（2026-12 实测无需签名参数）。"""
    headers = {
        "User-Agent": UA,
        "Referer": "https://www.douyin.com/",
        "Accept": "*/*",
        "Cookie": cookie_header(),
    }
    _, j = http_json_retry(FRIEND_API, headers=headers)
    return normalize_friends(extract_friend_items(j))


def fetch_friend_list():
    """直接接口优先；失败再退回抓包模板。返回互关(优先)好友列表。"""
    items = []
    direct_err = None
    try:
        items = _fetch_friend_list_direct()
    except Exception as exc:
        direct_err = exc

    if not items:
        templates = load_templates()
        tpl = templates.get("friend") or templates.get("user_info")
        if tpl:
            url = re.sub(r"([?&]count=)\d+", r"\g<1>100", tpl["url"])
            headers = dict(tpl.get("headers") or {})
            headers.pop("Content-Length", None)
            if not get_header(headers, "Cookie"):
                set_header(headers, "Cookie", cookie_header())
            body = tpl.get("body")
            data = body.encode("utf-8") if body else None
            _, j = http_json(url, method=tpl.get("method") or "GET", headers=headers, data=data)
            items = normalize_friends(extract_friend_items(j))

    if not items:
        msg = f"（直接接口错误: {direct_err}）" if direct_err else ""
        raise RuntimeError("好友接口没有返回列表，可能需要重新抓模板或重新登录 " + msg)

    all_items = list(items)
    save_json(DATA / "friends_all.json", all_items)

    mutual = [x for x in items if x["social_relation_type"] > 0]
    if not mutual:
        mutual = [x for x in items if x["follow_status"] == 1 and x["follower_status"] == 1]
    if not mutual:
        mutual = items  # 识别不出互关就用全部，但给出提示
        eprint("提示：无法确认哪些是互关，先使用返回的全部好友")
    return mutual


def cmd_friends(_args):
    friends = fetch_friend_list()
    save_json(FRIENDS_PATH, friends)
    print(f"已保存 {len(friends)} 个好友 → {FRIENDS_PATH}")
    for f in friends[:30]:
        print(f"  {f['nickname']}  {f['sec_uid']}")
    if len(friends) > 30:
        print(f"  … 其余 {len(friends) - 30} 个见文件")
    return 0


# --------------------------------------------------------------------------- #
# 在线状态
# --------------------------------------------------------------------------- #
def fetch_active(sec_uids, chunk_size=20):
    """返回 {sec_uid: last_active_time(秒, 可能是 0)}"""
    result = {}
    sid = require_sessionid()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded; utf-8",
        "Accept": "*/*",
        "Referer": "https://www.douyin.com/",
        "User-Agent": UA,
        "Cookie": "sessionid=" + sid,
    }
    for i in range(0, len(sec_uids), chunk_size):
        chunk = sec_uids[i : i + chunk_size]
        body = parse.urlencode(
            {"sec_user_ids": json.dumps(chunk, separators=(",", ":")), "source": "heartbeat"}
        ).encode("utf-8")
        _, j = http_json_retry(ACTIVE_API, method="POST", headers=headers, data=body)
        if isinstance(j, dict) and j.get("status_code") not in (0, None):
            msg = j.get("status_msg") or ""
            hint = "（登录态失效：重新登录抖音并重抓/重新填 sessionid）" if j.get("status_code") == 8 else ""
            raise RuntimeError(f"接口返回 status_code={j.get('status_code')} {msg}{hint}")
        data = (j or {}).get("data") or []
        if not isinstance(data, list):
            continue
        for d in data:
            if not isinstance(d, dict):
                continue
            sid2 = d.get("sec_user_id") or d.get("sec_uid")
            lat = d.get("last_active_time")
            if sid2:
                try:
                    result[sid2] = int(lat) if lat is not None else 0
                except (TypeError, ValueError):
                    result[sid2] = 0
    return result


def cmd_probe(_args):
    sid = require_sessionid()
    headers = {
        "User-Agent": UA,
        "Referer": "https://www.douyin.com/",
        "Cookie": "sessionid=" + sid,
        "Accept": "*/*",
    }
    _, j = http_json(SELF_API, headers=headers)
    code = j.get("status_code") if isinstance(j, dict) else None
    user = None
    if isinstance(j, dict):
        user = j.get("user")
        if user is None and isinstance(j.get("data"), dict):
            user = j["data"].get("user")
    if code in (0, None) and isinstance(user, dict) and user.get("nickname"):
        print(f"登录有效：{user.get('nickname')}  uid={user.get('uid')}")
        return 0
    msg = j.get("status_msg") if isinstance(j, dict) else ""
    eprint(f"登录校验失败：status_code={code} {msg}")
    return 1


# --------------------------------------------------------------------------- #
# 目标列表 / 状态 / 轮询
# --------------------------------------------------------------------------- #
def build_targets(cfg, friends):
    """合并 config.json 里的手动目标（name = 备注）与自动好友列表。
    返回 [{sec_uid, name(显示名: 备注优先), nickname(接口昵称), remark(手设备注)}]"""
    targets = {}
    if cfg.get("use_auto_friends", True):
        for f in friends:
            sec = f["sec_uid"]
            nick = f.get("nickname") or sec[:10]
            targets[sec] = {"sec_uid": sec, "nickname": nick, "remark": "", "name": nick}
    for t in cfg.get("targets") or []:
        if not isinstance(t, dict):
            continue
        sec = t.get("sec_uid") or t.get("sec_user_id")
        if not sec:
            continue
        nm = (t.get("name") or "").strip()
        cur = targets.get(sec)
        if cur is None:
            cur = {"sec_uid": sec, "nickname": nm or sec[:10], "remark": "", "name": nm or sec[:10]}
        if nm:
            cur["remark"] = nm
            cur["name"] = nm
        targets[sec] = cur
    return list(targets.values())


def load_state():
    st = load_json(STATE_PATH, {})
    if not isinstance(st, dict):
        st = {}
    st.setdefault("users", {})
    st.setdefault("events", [])
    return st


def set_remark(sec_uid, remark):
    """看板设置备注：写回 config.json 的 targets，并同步 state / DB 的名字。返回 (ok, name_or_error)。"""
    sec_uid = (sec_uid or "").strip()
    remark = " ".join((remark or "").split())[:40]   # 去换行/折叠空格，限 40 字
    if not sec_uid:
        return False, "缺少 sec_uid"

    friends = load_json(FRIENDS_PATH, [])
    nick = ""
    for f in friends:
        if isinstance(f, dict) and f.get("sec_uid") == sec_uid:
            nick = f.get("nickname") or ""
            break

    with _CONFIG_LOCK:
        cfg = load_config()
        auto = cfg.get("use_auto_friends", True)
        out = []
        replaced = False
        for t in cfg.get("targets") or []:
            if not isinstance(t, dict):
                continue
            tsec = t.get("sec_uid") or t.get("sec_user_id")
            if tsec == sec_uid:
                if replaced:
                    continue
                replaced = True
                if remark:
                    out.append({"name": remark, "sec_uid": sec_uid})
                elif auto and nick:
                    pass  # 清空备注：丢掉 override，自动列表会显示回昵称
                else:
                    out.append({"name": nick or t.get("name") or sec_uid[:10], "sec_uid": sec_uid})
            else:
                out.append(t)
        if remark and not replaced:
            out.append({"name": remark, "sec_uid": sec_uid})
        cfg["targets"] = out
        save_json(CONFIG_PATH, cfg)

    new_name = remark or nick or sec_uid[:10]

    state = load_state()
    u = state.get("users", {}).get(sec_uid)
    if isinstance(u, dict):
        old_name = u.get("name")
        u["name"] = new_name
        u["remark"] = remark
        if nick:
            u["nickname"] = nick
        elif not u.get("nickname"):
            u["nickname"] = new_name
        # 事件列表里同样按名字替换（事件没有 sec_uid，只按旧显示名匹配）
        for ev in state.get("events", []):
            if isinstance(ev, dict) and (ev.get("sec_uid") == sec_uid or ev.get("name") == old_name):
                ev["name"] = new_name
        save_json(STATE_PATH, state)

    # 历史/时段/事件里该 sec_uid 的名字统一改成新显示名
    con = db_connect()
    con.execute("UPDATE observations SET name=? WHERE sec_uid=?", (new_name, sec_uid))
    con.execute("UPDATE sessions SET name=? WHERE sec_uid=?", (new_name, sec_uid))
    con.execute("UPDATE events SET name=? WHERE sec_uid=?", (new_name, sec_uid))
    con.commit()
    con.close()

    try:
        save_json(DASHBOARD_PATH, build_dashboard(state, cfg))
    except Exception:
        pass
    return True, new_name


def _hidden_map(cfg):
    h = cfg.get("hidden") if isinstance(cfg, dict) else None
    return h if isinstance(h, dict) else {}


def _hidden_active_for_user(ent, u, now):
    """当前是否仍应隐藏该用户。days 过期失效；until_online 在隐藏后出现新一次上线（since > at）时失效。"""
    if not isinstance(ent, dict) or not isinstance(u, dict):
        return False
    mode = ent.get("mode")
    if mode == "days":
        return now < int(ent.get("until") or 0)
    if mode == "until_online":
        at = int(ent.get("at") or 0)
        if not at:
            return False
        if u.get("online") and int(u.get("since") or 0) > at:
            return False
        return True
    return False


def hidden_for_dashboard(cfg, state, now):
    hidden = _hidden_map(cfg)
    users = state.get("users", {}) if isinstance(state, dict) else {}
    out = []
    for sec, ent in hidden.items():
        if not isinstance(sec, str) or not isinstance(ent, dict):
            continue
        u = users.get(sec)
        if not isinstance(u, dict):
            continue
        if not _hidden_active_for_user(ent, u, now):
            continue
        mode = ent.get("mode")
        name = u.get("name") or ent.get("name") or sec[:10]
        if mode == "days":
            until = int(ent.get("until") or 0)
            if now >= until:
                continue
            out.append({"sec_uid": sec, "name": name, "mode": "days", "until": until,
                        "days": int(ent.get("days") or 1)})
        elif mode == "until_online":
            out.append({"sec_uid": sec, "name": name, "mode": "until_online", "at": int(ent.get("at") or 0)})
    out.sort(key=lambda x: (x.get("name") or "").lower())
    return out


def set_hidden(sec_uid, mode, days=None):
    sec_uid = (sec_uid or "").strip()
    if not sec_uid:
        return False, "缺少 sec_uid"
    now = int(time.time())
    with _CONFIG_LOCK:
        cfg = load_config()
        hidden = dict(_hidden_map(cfg))
        if mode == "until_online":
            hidden[sec_uid] = {"mode": "until_online", "at": now}
        elif mode == "days":
            try:
                days = int(days)
            except Exception:
                return False, "天数不对"
            if days < 1 or days > 3650:
                return False, "天数需在 1-3650 之间"
            hidden[sec_uid] = {"mode": "days", "at": now, "days": days, "until": now + days * 86400}
        else:
            return False, "未知的隐藏方式"
        cfg["hidden"] = hidden
        save_json(CONFIG_PATH, cfg)
    try:
        save_json(DASHBOARD_PATH, build_dashboard(load_state(), cfg))
    except Exception:
        pass
    return True, "ok"


def unhide_user(sec_uid):
    sec_uid = (sec_uid or "").strip()
    if not sec_uid:
        return False, "缺少 sec_uid"
    with _CONFIG_LOCK:
        cfg = load_config()
        hidden = dict(_hidden_map(cfg))
        if sec_uid in hidden:
            hidden.pop(sec_uid, None)
            if hidden:
                cfg["hidden"] = hidden
            else:
                cfg.pop("hidden", None)
            save_json(CONFIG_PATH, cfg)
    try:
        save_json(DASHBOARD_PATH, build_dashboard(load_state(), cfg))
    except Exception:
        pass
    return True, "ok"


def cleanup_hidden(state):
    """清理过期/已再次上线的隐藏项，避免 until_online 在好友下线后又重新隐藏。"""
    with _CONFIG_LOCK:
        cfg = load_config()
        hidden = _hidden_map(cfg)
        if not hidden:
            return False, cfg
        users = state.get("users", {}) if isinstance(state, dict) else {}
        now = int(time.time())
        changed = False
        for sec, ent in list(hidden.items()):
            if not isinstance(ent, dict):
                hidden.pop(sec, None)
                changed = True
                continue
            mode = ent.get("mode")
            if mode == "days":
                if now >= int(ent.get("until") or 0):
                    hidden.pop(sec, None)
                    changed = True
            elif mode == "until_online":
                at = int(ent.get("at") or 0)
                u = users.get(sec)
                if not isinstance(u, dict) or (u.get("online") and int(u.get("since") or 0) > at):
                    hidden.pop(sec, None)
                    changed = True
            else:
                hidden.pop(sec, None)
                changed = True
        if changed:
            if hidden:
                cfg["hidden"] = hidden
            else:
                cfg.pop("hidden", None)
            save_json(CONFIG_PATH, cfg)
        return changed, cfg


def set_star(sec_uid, starred):
    """看板设置/取消「特别关注」：存到 config.json 的 starred 列表。"""
    sec_uid = (sec_uid or "").strip()
    if not sec_uid:
        return False, "缺少 sec_uid"
    with _CONFIG_LOCK:
        cfg = load_config()
        stars = [x for x in (cfg.get("starred") or []) if isinstance(x, str) and x]
        if starred:
            if sec_uid not in stars:
                stars.append(sec_uid)
        else:
            stars = [x for x in stars if x != sec_uid]
        cfg["starred"] = stars
        save_json(CONFIG_PATH, cfg)
    try:
        save_json(DASHBOARD_PATH, build_dashboard(load_state(), cfg))
    except Exception:
        pass
    return True, bool(starred)


def append_csv_rows(rows):
    exists = CSV_PATH.exists()
    with open(CSV_PATH, "a", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        if not exists:
            w.writerow(["时间", "好友", "状态", "在线", "原始状态"])
        for r in rows:
            w.writerow(r)


# --------------------------------------------------------------------------- #
# SQLite 落库：observations（每次采样一行）/ sessions（上下线时段）/ events
# --------------------------------------------------------------------------- #
def _bj_text(ts):
    return datetime.fromtimestamp(ts, BJT).strftime("%Y-%m-%d %H:%M:%S")


def _utc_text(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def db_connect():
    con = sqlite3.connect(str(DB_PATH), timeout=15)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            time_utc TEXT NOT NULL,
            time_bj TEXT NOT NULL,
            sec_uid TEXT NOT NULL,
            name TEXT NOT NULL,
            online INTEGER NOT NULL,
            status TEXT NOT NULL,
            last_active INTEGER NOT NULL DEFAULT 0,
            raw TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_obs_uid_ts ON observations(sec_uid, ts);
        CREATE INDEX IF NOT EXISTS idx_obs_ts ON observations(ts);
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sec_uid TEXT NOT NULL,
            name TEXT NOT NULL,
            start_ts INTEGER NOT NULL,
            end_ts INTEGER NOT NULL,
            duration_sec INTEGER NOT NULL,
            start_bj TEXT NOT NULL,
            end_bj TEXT NOT NULL,
            ongoing INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_sess_uid_start ON sessions(sec_uid, start_ts);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            time_bj TEXT NOT NULL,
            sec_uid TEXT,
            name TEXT,
            type TEXT NOT NULL,
            last_active INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    return con


def _positive(ts, lat, window=60):
    """本轮采样是否「命中」：last_active_time 在 window 秒内。"""
    return bool(lat) and 0 <= ts - lat <= window


def db_observation(con, ts, sec, name, positive, lat):
    lat = int(lat or 0)
    raw = ("last_active=" + _utc_text(lat) + " UTC") if lat else "unknown"
    con.execute(
        "INSERT INTO observations(ts,time_utc,time_bj,sec_uid,name,online,status,last_active,raw)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (ts, _utc_text(ts), _bj_text(ts), sec, name, 1 if positive else 0,
         "在线" if positive else "离线", lat, raw),
    )


def db_event(con, ts, sec, name, kind, lat):
    con.execute(
        "INSERT INTO events(ts,time_bj,sec_uid,name,type,last_active) VALUES(?,?,?,?,?,?)",
        (ts, _bj_text(ts), sec, name, kind, int(lat or 0)),
    )


def _ongoing_session(con, sec):
    return con.execute(
        "SELECT id, start_ts FROM sessions WHERE sec_uid=? AND ongoing=1 ORDER BY id DESC LIMIT 1",
        (sec,),
    ).fetchone()


def db_session_open(con, sec, name, ts):
    row = _ongoing_session(con, sec)
    if row is None:
        con.execute(
            "INSERT INTO sessions(sec_uid,name,start_ts,end_ts,duration_sec,start_bj,end_bj,ongoing)"
            " VALUES(?,?,?,?,?,?,?,1)",
            (sec, name, ts, ts, 0, _bj_text(ts), _bj_text(ts)),
        )
    else:
        db_session_set_end(con, sec, name, ts)


def db_session_set_end(con, sec, name, end_ts):
    """更新 ongoing 会话的 end/duration（end_ts 可以是回填的下线时间）。"""
    row = _ongoing_session(con, sec)
    if row is None:
        return
    sid, start = row
    con.execute(
        "UPDATE sessions SET name=?, end_ts=?, duration_sec=?, end_bj=? WHERE id=?",
        (name, int(end_ts), max(0, int(end_ts) - int(start)), _bj_text(end_ts), sid),
    )


def db_session_close(con, sec, name, end_ts):
    row = _ongoing_session(con, sec)
    if row is None:
        return
    sid, start = row
    con.execute(
        "UPDATE sessions SET name=?, end_ts=?, duration_sec=?, end_bj=?, ongoing=0 WHERE id=?",
        (name, int(end_ts), max(0, int(end_ts) - int(start)), _bj_text(end_ts), sid),
    )


def rebuild_history(con, hold_seconds, window=60):
    """按新规则从 observations 全量重建 sessions / events，并重算 observations.online（是否命中）。

    规则：
      1. last_active 在 window 秒内 => 本轮「命中」；离线->命中 时，上线时间 = 该次采样时间；
      2. 最后一次命中之后 hold 秒内仍算在线（显示在线，允许接口短暂没数据）；
      3. 超过 hold 仍无命中 => 确认下线，但下线时间回填到「最后一次命中之后第一次未命中」的采样时间。
    返回 (finals, all_events)。只依赖 observations 的 ts 与 last_active。
    """
    rows = con.execute(
        "SELECT id, ts, sec_uid, name, last_active FROM observations ORDER BY ts, id"
    ).fetchall()

    upd = []
    for oid, ts, sec, name, lat in rows:
        pos = 1 if _positive(ts, lat, window) else 0
        upd.append((pos, "在线" if pos else "离线", oid))
    con.executemany("UPDATE observations SET online=?, status=? WHERE id=?", upd)

    con.execute("DELETE FROM sessions")
    con.execute("DELETE FROM events")

    by_sec = {}
    for oid, ts, sec, name, lat in rows:
        by_sec.setdefault(sec, []).append((ts, name, lat))

    finals = {}
    all_events = []
    for sec, items in by_sec.items():
        online = False
        start = 0
        last_pos = 0
        pending = 0
        cur_id = None
        for ts, name, lat in items:
            pos = _positive(ts, lat, window)
            if pos:
                if not online:
                    online = True
                    start = ts
                    last_pos = ts
                    pending = 0
                    cur = con.execute(
                        "INSERT INTO sessions(sec_uid,name,start_ts,end_ts,duration_sec,start_bj,end_bj,ongoing)"
                        " VALUES(?,?,?,?,?,?,?,1)",
                        (sec, name, ts, ts, 0, _bj_text(ts), _bj_text(ts)),
                    )
                    cur_id = cur.lastrowid
                    all_events.append((ts, sec, name, "online", lat, 0))
                else:
                    last_pos = ts
                    pending = 0
                    con.execute(
                        "UPDATE sessions SET name=?, end_ts=?, duration_sec=?, end_bj=? WHERE id=?",
                        (name, ts, max(0, ts - start), _bj_text(ts), cur_id),
                    )
            elif online:
                if not pending:
                    pending = ts
                if ts - last_pos > hold_seconds:
                    con.execute(
                        "UPDATE sessions SET name=?, end_ts=?, duration_sec=?, end_bj=?, ongoing=0 WHERE id=?",
                        (name, pending, max(0, pending - start), _bj_text(pending), cur_id),
                    )
                    all_events.append((pending, sec, name, "offline", lat, max(0, pending - start)))
                    online = False
                    start = 0
                    last_pos = 0
                    pending = 0
                    cur_id = None
                else:
                    con.execute(
                        "UPDATE sessions SET name=?, end_ts=?, duration_sec=?, end_bj=? WHERE id=?",
                        (name, pending, max(0, pending - start), _bj_text(pending), cur_id),
                    )
        finals[sec] = {
            "name": items[-1][1],
            "online": online,
            "since": start if online else 0,
            "last_online_detect": last_pos if online else 0,
            "pending_offline_ts": pending if online else 0,
            "last_active": int(items[-1][2] or 0),
            "last_poll": int(items[-1][0]),
        }

    all_events.sort(key=lambda x: x[0])
    for ts, sec, name, kind, lat, dur in all_events:
        db_event(con, ts, sec, name, kind, lat)
    return finals, all_events


def db_backfill_from_csv(con, hold=None):
    """数据库为空时，把已有 DouyinOnline.csv 的历史采样导进来，再按新规则重建 sessions。"""
    if not CSV_PATH.exists():
        return
    if con.execute("SELECT COUNT(*) FROM observations").fetchone()[0] > 0:
        return

    name_to_sec = {}
    for fn in (FRIENDS_PATH, DATA / "friends_all.json"):
        for f in load_json(fn, []):
            if isinstance(f, dict) and f.get("sec_uid"):
                name_to_sec.setdefault(f.get("nickname"), f["sec_uid"])
    for t in load_config().get("targets") or []:
        if isinstance(t, dict) and t.get("sec_uid"):
            name_to_sec[t.get("name")] = t["sec_uid"]

    n = 0
    with open(CSV_PATH, "r", encoding="utf-8-sig", newline="") as fh:
        rd = csv.reader(fh)
        next(rd, None)
        for row in rd:
            if len(row) < 5:
                continue
            try:
                dt = datetime.strptime(row[0].strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            ts = int(dt.timestamp())
            name = row[1]
            online = 1 if row[3].strip().lower() in ("true", "1", "在线", "yes") else 0
            m = re.search(r"last_active=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC", row[4] or "")
            lat = 0
            if m:
                lat = int(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
            sec = name_to_sec.get(name) or ("name:" + name)
            con.execute(
                "INSERT INTO observations(ts,time_utc,time_bj,sec_uid,name,online,status,last_active,raw)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (ts, _utc_text(ts), _bj_text(ts), sec, name, online,
                 "在线" if online else "离线", lat, row[4]),
            )
            n += 1
    if n:
        if hold is None:
            hold = int(load_config().get("online_hold_seconds", 200))
        rebuild_history(con, hold)
        print(f"[db] 从 CSV 回填 {n} 条采样记录，并按新规则重建 sessions")


def poll_once(cfg, state, friends_cache):
    """返回 (users, events) 并更新 state。新规则：命中 60s / 容忍在线 hold 秒 / 下线时间回填。"""
    if cfg.get("use_auto_friends", True):
        last_fetch = state.get("friends_fetched_at", 0)
        need = time.time() - last_fetch > int(cfg.get("friends_refresh_minutes", 30)) * 60
        if need or not friends_cache:
            try:
                fresh = fetch_friend_list()
                friends_cache[:] = fresh
                save_json(FRIENDS_PATH, fresh)
                state["friends_fetched_at"] = time.time()
                state.pop("friends_error", None)
            except Exception as exc:
                state["friends_error"] = str(exc)
        if not friends_cache:
            cached = load_json(FRIENDS_PATH, [])
            if isinstance(cached, list):
                friends_cache[:] = cached

    targets = build_targets(cfg, friends_cache)
    if not targets:
        raise RuntimeError("没有监控目标：先运行 friends 命令，或在 config.json 的 targets 里加 {name, sec_uid}")

    # 清掉已不在当前目标里的旧用户（仅在 state 层清理，SQLite 历史保留）
    target_secs = {t["sec_uid"] for t in targets}
    for stale in [k for k in list(state.get("users", {}).keys()) if k not in target_secs]:
        state["users"].pop(stale, None)
    if isinstance(state.get("events"), list):
        state["events"] = [e for e in state["events"] if isinstance(e, dict) and (e.get("sec_uid") or "") in target_secs]

    active = fetch_active([t["sec_uid"] for t in targets])
    now = int(time.time())
    window = int(cfg.get("online_window_seconds", 60))   # Rule 1：命中窗口
    hold = int(cfg.get("online_hold_seconds", 200))      # Rule 2/3：命中后仍算在线的容忍时长
    users = state["users"]
    events = state["events"]
    rows = []

    con = db_connect()
    db_backfill_from_csv(con, hold)

    for t in targets:
        sec = t["sec_uid"]
        name = t["name"]
        lat = int(active.get(sec, 0) or 0)
        prev = users.get(sec, {})
        prev_online = bool(prev.get("online"))
        since = int(prev.get("since") or 0)
        last_det = int(prev.get("last_online_detect") or 0) or since
        pending = int(prev.get("pending_offline_ts") or 0)
        prev_poll = int(prev.get("last_poll") or 0)

        # 监控停过 >5 分钟：把旧会话按最可靠的时间点收尾，不把停机时间算成在线
        if prev and prev_online and prev_poll and now - prev_poll > 300:
            close_ts = pending or last_det or prev_poll
            events.insert(0, {"time": _bj_text(close_ts), "ts": close_ts, "name": name, "type": "offline", "last_active": 0,
                              "sec_uid": sec, "duration": max(0, close_ts - since) if since else 0})
            db_event(con, close_ts, sec, name, "offline", 0)
            db_session_close(con, sec, name, close_ts)
            prev_online = False
            since = 0
            last_det = 0
            pending = 0

        pos = _positive(now, lat, window)

        if pos:
            if not prev_online:
                since = now
                events.insert(0, {"time": now_bjt_text(), "ts": now, "name": name, "type": "online", "last_active": lat,
                                  "sec_uid": sec})
                db_event(con, now, sec, name, "online", lat)
                db_session_open(con, sec, name, now)
            else:
                if not since:
                    since = now
                db_session_set_end(con, sec, name, now)
            last_det = now
            pending = 0
            online = True
        elif prev_online:
            if not pending:
                pending = now
            if now - last_det > hold:
                # 确认下线；下线时间回填到「最后一次命中之后第一次未命中」的采样时间
                events.insert(0, {"time": _bj_text(pending), "ts": pending, "name": name, "type": "offline", "last_active": lat,
                                  "sec_uid": sec, "duration": max(0, pending - since) if since else 0})
                db_event(con, pending, sec, name, "offline", lat)
                db_session_close(con, sec, name, pending)
                online = False
                since = 0
                last_det = 0
                pending = 0
            else:
                online = True
                db_session_set_end(con, sec, name, pending)
        else:
            online = False
            since = 0
            pending = 0
            last_det = 0

        users[sec] = {
            "name": name,
            "nickname": t.get("nickname") or name,
            "remark": t.get("remark") or "",
            "sec_uid": sec,
            "online": online,
            "since": since if online else 0,
            "last_active": lat,
            "last_poll": now,
            "last_online_detect": last_det if online else 0,
            "pending_offline_ts": pending if online else 0,
        }

        lat_text = (_utc_text(lat) + " UTC") if lat else "unknown"
        rows.append(
            [
                _utc_text(now),
                name,
                "在线" if online else "离线",
                "true" if online else "false",
                f"last_active={lat_text}",
            ]
        )
        db_observation(con, now, sec, name, pos, lat)

    state["events"] = events[:500]
    state["last_poll"] = now
    state["last_poll_text"] = now_bjt_text()
    state["error"] = ""
    state["online_window_seconds"] = window
    state["online_hold_seconds"] = hold
    append_csv_rows(rows)
    con.commit()
    con.close()
    return users


def recent_sessions_summary(now=None):
    """返回 {sec_uid: {"count", "seconds", "sessions":[{start_ts,end_ts,duration,ongoing}]}}。
    窗口为最近 24 小时 [now-86400, now]：统计与窗口有重叠的在线时段，进行中的算到 now。"""
    now_ts = int(now if now is not None else time.time())
    start = now_ts - 86400
    out = {}
    try:
        con = db_connect()
        rows = con.execute(
            "SELECT sec_uid, start_ts, end_ts, ongoing FROM sessions "
            "WHERE (ongoing=1 OR end_ts > ?) AND start_ts < ? ORDER BY start_ts",
            (start, now_ts),
        ).fetchall()
        con.close()
    except Exception:
        return out
    for sec, st, en, ong in rows:
        st = int(st)
        en = int(en)
        a_ = max(st, start)
        b_ = now_ts if ong else min(en, now_ts)
        if b_ <= a_:
            continue
        rec = out.setdefault(sec, {"sessions": []})
        rec["sessions"].append(
            {"start_ts": a_, "end_ts": b_, "duration": b_ - a_, "ongoing": bool(ong)}
        )
    for sec, rec in out.items():
        rec["sessions"].sort(key=lambda x: x["start_ts"], reverse=True)
        rec["count"] = len(rec["sessions"])
        rec["seconds"] = sum(x["duration"] for x in rec["sessions"])
    return out


def build_dashboard(state, cfg):
    now = int(time.time())
    st_users = state.get("users", {}) if isinstance(state, dict) else {}
    hidden_cfg = _hidden_map(cfg)
    hidden_secs = set()
    for _sec, _ent in hidden_cfg.items():
        _u = st_users.get(_sec)
        if isinstance(_u, dict) and _hidden_active_for_user(_ent, _u, now):
            hidden_secs.add(_sec)
    users = [u for u in st_users.values() if (u.get("sec_uid") or "") not in hidden_secs]
    starred = {str(x) for x in (cfg.get("starred") or []) if isinstance(x, str) and x}
    def _sort_key(u):
        online = bool(u.get("online"))
        sec = u.get("sec_uid") or ""
        has_data = bool(u.get("last_active")) or (online and bool(u.get("since")))
        return (not online, not (sec in starred), not has_data, (u.get("name") or "").lower())
    users.sort(key=_sort_key)
    def fmt_ts(ts):
        if not ts:
            return "—"
        return datetime.fromtimestamp(ts, BJT).strftime("%m-%d %H:%M:%S")
    out = []
    recent = recent_sessions_summary(now)
    for u in users:
        lat = u.get("last_active") or 0
        age = (now - int(lat)) if lat else None
        online = bool(u.get("online"))
        since = u.get("since") or 0
        sec = u.get("sec_uid") or ""
        out.append(
            {
                "name": u.get("name"),
                "nickname": u.get("nickname") or u.get("name"),
                "remark": u.get("remark") or "",
                "sec_uid": sec,
                "starred": sec in starred,
                "online": online,
                "since": fmt_ts(since) if since else "",
                "since_ts": int(since) if since else 0,
                "online_seconds": max(0, now - int(since)) if online and since else None,
                "last_active": fmt_ts(lat) if lat else "未知",
                "last_active_ts": int(lat) if lat else 0,
                "last_active_age": int(age) if age is not None else None,
                "recent_count": (recent.get(sec) or {}).get("count", 0),
                "recent_seconds": (recent.get(sec) or {}).get("seconds", 0),
                "recent_sessions": (recent.get(sec) or {}).get("sessions", []),
            }
        )

    by_sec = {u["sec_uid"]: u for u in out if u.get("sec_uid")}
    by_name = {u.get("name"): u for u in out}
    raw = []
    for e in state.get("events", []) or []:
        if not isinstance(e, dict):
            continue
        sec = e.get("sec_uid") or ""
        if not sec:
            mu = by_name.get(e.get("name"))
            sec = (mu or {}).get("sec_uid") or ""
        if not sec or sec not in by_sec:
            continue
        raw.append(
            {
                "time": e.get("time", ""),
                "ts": e.get("ts") or 0,
                "name": e.get("name", ""),
                "type": e.get("type", ""),
                "duration": e.get("duration"),
                "sec_uid": sec,
                "starred": sec in starred,
                "pinned": False,
            }
        )

    # 特别关注：最近一次上下线置顶；如果当前在线，则只置顶当前这次上线的上线时间
    pinned = []
    pinned_keys = set()
    for sec in starred:
        if sec in hidden_secs:
            continue
        u = by_sec.get(sec)
        if u and u.get("online") and u.get("since_ts"):
            ts = u["since_ts"]
            pinned.append(
                {
                    "time": _bj_text(ts),
                    "ts": ts,
                    "name": u.get("name") or "",
                    "type": "online",
                    "duration": 0,
                    "sec_uid": sec,
                    "starred": True,
                    "pinned": True,
                }
            )
            pinned_keys.add((sec, ts, "online"))
        else:
            cand = next((x for x in raw if x.get("sec_uid") == sec), None)
            if cand is not None:
                c = dict(cand)
                c["starred"] = True
                c["pinned"] = True
                pinned.append(c)
                pinned_keys.add((c.get("sec_uid"), c.get("ts"), c.get("type")))
    pinned.sort(key=lambda x: x.get("ts") or 0, reverse=True)
    normal = [x for x in raw if (x.get("sec_uid"), x.get("ts"), x.get("type")) not in pinned_keys]
    events_out = (pinned + normal)[:60]

    hidden_list = hidden_for_dashboard(cfg, state, now)
    return {
        "updated_at": now_bjt_text(),
        "now_ts": now,
        "last_poll_text": state.get("last_poll_text", ""),
        "error": state.get("error", "") or state.get("friends_error", ""),
        "online_count": sum(1 for u in users if u.get("online")),
        "total": len(users),
        "hidden_count": len(hidden_list),
        "hidden": hidden_list,
        "users": out,
        "events": events_out,
        "source": "api",
    }


# --------------------------------------------------------------------------- #
# 看板
# --------------------------------------------------------------------------- #
DASHBOARD_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>抖音在线监控</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">
<meta name="theme-color" content="#0f1115">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="在线监控">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<style>
  :root{
    color-scheme:dark;
    --bg:#0f1115; --surface:#15181e; --surface-2:#1b1f27; --raised:#222733;
    --line:rgba(232,237,246,.08); --line-strong:rgba(232,237,246,.16);
    --text:#e8ebf1; --text-2:#a5adbb; --muted:#7a8394;
    --green:#4cc38a; --amber:#e2b45f; --amber-soft:rgba(226,180,95,.10); --red:#e5484d;
    --mono:ui-monospace,"SF Mono","Cascadia Mono",Consolas,monospace;
    --sans:"PingFang SC","Microsoft YaHei UI","Microsoft YaHei","Noto Sans SC",system-ui,sans-serif;
  }
  *{box-sizing:border-box}
  html,body{margin:0}
  body{background:var(--bg);color:var(--text);font:14px/1.6 var(--sans);-webkit-font-smoothing:antialiased;font-variant-numeric:tabular-nums}
  button,input{font:inherit;color:inherit}
  .app{max-width:1240px;margin:0 auto;padding:24px 24px 48px;animation:enter .3s cubic-bezier(.22,1,.36,1) both}
  @keyframes enter{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
  @media (prefers-reduced-motion:reduce){.app{animation:none}}
  .top{display:flex;align-items:flex-start;justify-content:space-between;gap:24px;padding-bottom:20px;border-bottom:1px solid var(--line);margin-bottom:20px}
  .brand{display:flex;align-items:center;gap:12px;min-width:0}
  .brand img{width:36px;height:36px;border-radius:9px;display:block}
  h1{font-size:18px;line-height:1.4;font-weight:600;margin:0}
  .sub{font-size:12px;color:var(--muted);margin-top:2px}
  .stats{display:flex;gap:32px;flex:none}
  .stat{display:flex;flex-direction:column;gap:2px}
  .stat-k{font-size:12px;color:var(--muted)}
  .stat-v{font-size:22px;font-weight:600;line-height:1.2;color:var(--text)}
  .stat-v .of{font-size:13px;font-weight:400;color:var(--muted);margin-left:2px}
  .stat-v.small{font-size:13px;font-weight:400;color:var(--text-2);font-family:var(--mono);margin-top:4px}
  .err{font-size:12px;color:var(--red);margin:0 0 12px}
  .err:empty{display:none}
  .panel{background:var(--surface);border:1px solid var(--line);border-radius:12px;overflow:hidden}
  .panel + .panel{margin-top:20px}
  .panel-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;padding:14px 20px 12px;border-bottom:1px solid var(--line)}
  .panel-head h2{font-size:14px;font-weight:500;margin:0;color:var(--text)}
  .hint{font-size:12px;color:var(--muted)}
  .table-wrap{overflow-x:auto}
  table{width:100%;border-collapse:collapse;min-width:640px}
  th{font-size:12px;font-weight:400;color:var(--muted);text-align:left;padding:10px 20px;border-bottom:1px solid var(--line);white-space:nowrap}
  td{padding:10px 20px;border-bottom:1px solid var(--line);vertical-align:middle}
  tbody tr:last-child td{border-bottom:0}
  tbody tr{transition:background-color .14s cubic-bezier(.22,1,.36,1)}
  tr.starred td:first-child{box-shadow:inset 2px 0 0 var(--amber)}
  .nmcell{max-width:260px}
  .person{display:flex;align-items:center;gap:4px;min-width:0}
  .nmtext{display:inline-block;max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text);font-weight:500}
  .iconbtn{display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;flex:none;border:0;border-radius:6px;background:transparent;color:var(--muted);cursor:pointer;transition:color .14s,background-color .14s}
  .iconbtn:hover{color:var(--text);background:var(--surface-2)}
  .iconbtn svg{display:block}
  .starbtn.on{color:var(--amber)}
  .starbtn.on svg{fill:currentColor}
  .editbtn{opacity:.55}
  .person:hover .editbtn,.editbtn:focus-visible{opacity:1}
  .ico{display:block;flex:none}
  .rmedit{width:150px;height:30px;padding:0 8px;border:1px solid var(--line-strong);border-radius:6px;background:var(--surface-2);color:var(--text);font-size:12px;outline:none}
  .rmedit::placeholder{color:var(--muted)}
  .rmedit:focus{border-color:rgba(232,237,246,.35)}
  .edit-actions{display:inline-flex;align-items:center;gap:2px;margin-left:4px}
  .status{display:inline-flex;align-items:center;gap:7px;font-size:13px;white-space:nowrap}
  .dot{width:7px;height:7px;border-radius:50%;background:#4b5262;flex:none}
  .dot.on{background:var(--green)}
  .status.on{color:var(--green)}
  .status.off{color:var(--text-2)}
  .info{display:flex;flex-direction:column;gap:2px;line-height:1.45}
  .mainline{font-size:13px;color:var(--text);white-space:nowrap}
  .mainline.dur{font-weight:500}
  .subline{font-size:12px;color:var(--muted);white-space:nowrap}
  .muted{color:var(--muted)}
  .r24-cell{padding:0}
  .r24{display:flex;flex-direction:column;align-items:flex-start;justify-content:center;gap:2px;width:100%;padding:10px 20px;border:0;background:transparent;text-align:left;cursor:pointer;line-height:1.45;transition:background-color .14s}
  .r24 .subline{display:inline-flex;align-items:center;gap:4px}
  .r24-label{display:none}
  .hidden-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 20px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}
  .hidden-bar[hidden]{display:none}
  .linkbtn{border:0;background:transparent;color:var(--text-2);font-size:12px;cursor:pointer;padding:4px 8px;border-radius:6px;transition:color .14s,background-color .14s}
  .linkbtn:hover{color:var(--text);background:var(--surface-2)}
  .modal-box.small{max-width:400px}
  .field-label{display:block;font-size:12px;color:var(--muted);margin:16px 0 6px}
  .select{width:100%;height:38px;padding:0 10px;border:1px solid var(--line-strong);border-radius:8px;background:var(--surface-2);color:var(--text);font-size:13px;outline:none}
  .select:focus{border-color:rgba(232,237,246,.35)}
  .dialog-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:18px}
  .btn{height:34px;padding:0 14px;border-radius:8px;font-size:13px;cursor:pointer;border:1px solid transparent;transition:background-color .14s,color .14s,border-color .14s}
  .btn.ghost{background:transparent;border-color:var(--line-strong);color:var(--text-2)}
  .btn.ghost:hover{color:var(--text);background:var(--surface-2)}
  .btn.primary{background:#e8ebf1;color:#121418;font-weight:500}
  .btn.primary:hover{background:#d7dbe4}
  .btn.sm{height:28px;padding:0 10px;font-size:12px}
  .hlist{margin-top:14px;max-height:50vh;overflow-y:auto}
  .hrow{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 0;border-bottom:1px solid var(--line)}
  .hrow:last-child{border-bottom:0}
  .hrow .hname{font-size:13px;color:var(--text);font-weight:500;margin-right:8px}
  .hrow .hdesc{font-size:12px;color:var(--muted)}
  #rows tr{-webkit-touch-callout:none;-webkit-user-select:none;user-select:none}
  #rows .rmedit{-webkit-user-select:text;user-select:text}
  .chev{color:var(--muted);margin-left:2px}
  .events-pinned{padding:6px 4px 2px}
  .events-scroll{max-height:420px;overflow-y:auto;padding:6px 8px 8px;scrollbar-width:thin;scrollbar-color:#333a47 transparent}
  .ev{display:flex;align-items:center;gap:10px;padding:7px 12px;border-radius:6px;font-size:13px;line-height:1.55}
  .ev-type{display:inline-flex;align-items:center;gap:6px;flex:0 0 54px;color:var(--text-2);font-size:12px}
  .ev-type.on{color:var(--text-2)}
  .ev-type .dot{width:6px;height:6px}
  .ev-name{flex:0 0 168px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text)}
  .ev-name.star{display:inline-flex;align-items:center;gap:5px}
  .ev-name.star .ico{color:var(--amber);fill:currentColor}
  .ev-time{flex:1;min-width:0;color:var(--muted);font-size:12px;white-space:nowrap}
  .ev-time.mono{font-family:var(--mono)}
  .ev-dur{flex:none;color:var(--muted);font-size:12px;white-space:nowrap}
  .ev.pinned{background:var(--amber-soft);border:1px solid rgba(226,180,95,.22);border-left:2px solid var(--amber);border-radius:8px;padding:8px 12px;margin:4px 4px 6px}
  .ev.pinned .ev-name{color:var(--text);font-weight:500}
  .ev.pinned .ev-type{color:var(--amber)}
  .events .empty{padding:18px 20px;color:var(--muted);font-size:12px}
  .modal{position:fixed;inset:0;z-index:50;display:none;align-items:center;justify-content:center;padding:16px;background:rgba(7,9,12,.68)}
  .modal.show{display:flex}
  .modal-box{width:100%;max-width:520px;max-height:80vh;overflow-y:auto;background:var(--surface);border:1px solid var(--line-strong);border-radius:16px;padding:20px 24px 16px;box-shadow:0 16px 48px rgba(0,0,0,.45);animation:pop .2s cubic-bezier(.22,1,.36,1) both}
  @keyframes pop{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
  @media (prefers-reduced-motion:reduce){.modal-box{animation:none}}
  .modal-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}
  .modal-head b{font-size:15px;font-weight:600;line-height:1.5}
  .modal-sub{font-size:12px;color:var(--muted);margin-top:4px}
  .iconbtn.close{width:28px;height:28px;margin:-2px -6px 0 0}
  .tl-wrap{margin:16px 0 14px}
  .tl-bar{display:flex;gap:2px;height:32px}
  .tl-seg{flex:1;min-width:2px;border-radius:2px;cursor:pointer}
  .tl-seg:hover{outline:1px solid rgba(232,237,246,.5);outline-offset:1px}
  .tl-axis{display:flex;justify-content:space-between;font-size:10px;color:var(--muted);margin-top:6px;font-family:var(--mono)}
  .tl-legend{display:flex;align-items:center;gap:14px;font-size:11px;color:var(--muted);margin-top:8px;flex-wrap:wrap}
  .tl-legend .sw{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:5px;vertical-align:middle}
  .tl-legend .sw.on{background:var(--green)}
  .tl-legend .sw.off{background:#252b36}
  .tl-hint{margin-left:auto;color:var(--text-2);text-align:right;font-size:11px}
  .sess-title{font-size:12px;color:var(--muted);margin:14px 0 4px}
  .msess{display:flex;align-items:baseline;justify-content:space-between;gap:16px;padding:7px 0;border-bottom:1px solid var(--line);font-size:12px}
  .msess:last-child{border-bottom:0}
  .msess .mt{color:var(--text-2);font-family:var(--mono);white-space:nowrap}
  .msess .md{color:var(--muted);white-space:nowrap}
  .msess.ongoing .mt{color:var(--green)}
  .modal-empty{padding:12px 0;color:var(--muted);font-size:12px}
  :focus-visible{outline:2px solid rgba(232,237,246,.5);outline-offset:2px;border-radius:4px}
  @media (hover:hover){
    tbody tr:hover{background:rgba(232,237,246,.025)}
    .r24:hover{background:rgba(232,237,246,.03)}
    .ev:hover{background:rgba(232,237,246,.025)}
  }
  @media (max-width:700px){
    .app{padding:16px 12px 32px}
    .top{flex-direction:column;gap:14px}
    .stats{gap:24px}
    .panel-head{padding:12px 14px 10px}
    .hidden-bar{padding:10px 14px}
    .table-wrap{overflow:visible}
    table{display:block;min-width:0;width:100%}
    thead{display:none}
    tbody{display:block}
    #rows tr{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:start;gap:8px 12px;padding:12px 14px;border-bottom:1px solid var(--line)}
    #rows tr:last-child{border-bottom:0}
    #rows td{display:block;padding:0;border:0;min-width:0}
    #rows td.nmcell{grid-column:1;max-width:none;align-self:center}
    #rows td.status-cell{grid-column:2;align-self:center;justify-self:end}
    #rows td.info-cell{grid-column:1;align-self:center}
    #rows td.r24-cell{grid-column:2;justify-self:end;align-self:stretch;display:flex}
    .nmtext{max-width:min(200px,calc(100vw - 190px))}
    .iconbtn{width:32px;height:32px}
    .rmedit{width:120px}
    .r24{display:flex;flex-direction:column;align-items:flex-end;justify-content:center;width:auto;padding:0;text-align:right;gap:2px;line-height:1.45}
    .r24 .subline{justify-content:flex-end}
    .r24-label{display:block;font-size:11px;color:var(--muted);line-height:1.4}
    .info{align-items:flex-start}
    .info .mainline,.info .subline{white-space:normal;text-align:left}
    .status{padding-top:2px}
    tr.starred td:first-child{box-shadow:none}
    #rows tr.starred{box-shadow:inset 2px 0 0 var(--amber)}
    .events-pinned{padding:6px 2px 2px}
    .events-scroll{max-height:55vh;padding:6px 2px 8px}
    .ev{flex-wrap:wrap;gap:2px 10px;padding:8px 10px}
    .ev-type{flex:0 0 auto}
    .ev-name{flex:0 0 auto;max-width:calc(100% - 70px)}
    .ev-time{flex-basis:100%;white-space:normal}
    .ev-dur{flex-basis:100%}
    .ev.pinned{margin:4px 2px 6px}
    .modal-box{padding:16px 16px 12px;max-height:86vh}
    .modal-head b{font-size:14px}
    .tl-bar{height:28px}
    .sess-title{margin:12px 0 2px}
    .msess{gap:8px}
    .msess .mt{font-size:11px}
  }
</style>
</head>
<body>
<div class="app">
  <header class="top">
    <div class="brand">
      <div><h1>抖音在线监控</h1><div class="sub" id="sub">加载中…</div></div>
    </div>
    <div class="stats">
      <div class="stat"><span class="stat-k">在线</span><span class="stat-v"><b id="online">–</b><span class="of">/ <span id="total">–</span></span></span></div>
      <div class="stat"><span class="stat-k">最近采样</span><span class="stat-v small" id="lastpoll">–</span></div>
    </div>
  </header>
  <div class="err" id="err"></div>
  <section class="panel">
    <div class="table-wrap">
      <table>
        <thead><tr><th>好友</th><th>状态</th><th>在线情况</th><th>近24小时</th></tr></thead>
        <tbody id="rows"></tbody>
      </table>
    </div>
    <div class="hidden-bar" id="hidden-bar" hidden></div>
  </section>
  <section class="panel">
    <div class="panel-head"><h2>最近上下线</h2><span class="hint">特别关注置顶</span></div>
    <div class="events" id="events"></div>
  </section>
</div>
<div class="modal" id="modal" onclick="if(event.target===this) closeModal()">
  <div class="modal-box">
    <div class="modal-head">
      <div><b id="modal-title">近24小时在线明细</b><div class="modal-sub" id="modal-sub"></div></div>
      <button class="iconbtn close" onclick="closeModal()" aria-label="关闭" title="关闭"><svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>
    </div>
    <div class="tl-wrap">
      <div class="tl-bar" id="tl-bar"></div>
      <div class="tl-axis"><span>24小时前</span><span>18小时前</span><span>12小时前</span><span>6小时前</span><span>现在</span></div>
      <div class="tl-legend"><span><i class="sw on"></i>在线</span><span><i class="sw off"></i>离线</span><span class="tl-hint" id="tl-hint">点色块看时段</span></div>
    </div>
    <div class="sess-title">在线时段 · 最新在前</div>
    <div id="modal-list"></div>
  </div>
</div>
<div class="modal" id="hide-modal" onclick="if(event.target===this) closeHideModal()">
  <div class="modal-box small">
    <div class="modal-head">
      <div><b id="hide-title">隐藏好友</b><div class="modal-sub">只影响面板显示，历史与采样数据仍保留</div></div>
      <button class="iconbtn close" onclick="closeHideModal()" aria-label="关闭" title="关闭"><svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>
    </div>
    <label class="field-label" for="hide-mode">隐藏方式</label>
    <select id="hide-mode" class="select">
      <option value="until_online">临时删除（下次上线后自动恢复）</option>
      <option value="1">1 天内不再显示</option>
      <option value="3">3 天内不再显示</option>
      <option value="7">7 天内不再显示</option>
      <option value="30">30 天内不再显示</option>
    </select>
    <div class="dialog-actions"><button class="btn ghost" onclick="closeHideModal()">取消</button><button class="btn primary" onclick="confirmHide()">隐藏</button></div>
  </div>
</div>
<div class="modal" id="hidden-modal" onclick="if(event.target===this) closeHiddenList()">
  <div class="modal-box small">
    <div class="modal-head">
      <div><b>已隐藏的好友</b><div class="modal-sub">只影响面板显示，历史与采样数据仍保留</div></div>
      <button class="iconbtn close" onclick="closeHiddenList()" aria-label="关闭" title="关闭"><svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>
    </div>
    <div class="hlist" id="hidden-list"></div>
  </div>
</div>
<script>
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const ICON = {
  star: '<svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.525 2.295a.53.53 0 0 1 .95 0l2.31 4.679a2.12 2.12 0 0 0 1.595 1.16l5.166.756a.53.53 0 0 1 .294.904l-3.736 3.638a2.12 2.12 0 0 0-.611 1.878l.882 5.14a.53.53 0 0 1-.771.56l-4.618-2.428a2.12 2.12 0 0 0-1.973 0L6.396 21.01a.53.53 0 0 1-.77-.56l.881-5.139a2.12 2.12 0 0 0-.611-1.879L2.16 9.795a.53.53 0 0 1 .294-.906l5.165-.755a2.12 2.12 0 0 0 1.597-1.16z"/></svg>',
  pencil: '<svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/><path d="m15 5 4 4"/></svg>',
  check: '<svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>',
  x: '<svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>',
  chev: '<svg class="ico chev" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg>'
};
function fmtDur(sec){
  sec = Math.max(0, Math.floor(sec || 0));
  if (sec < 60) return sec + ' 秒';
  const m = Math.floor(sec / 60);
  if (m < 60) return m + ' 分钟';
  const h = Math.floor(m / 60), mm = m % 60;
  if (h < 24) return h + ' 小时' + (mm ? ' ' + mm + ' 分钟' : '');
  const d = Math.floor(h / 24), hh = h % 24;
  return d + ' 天' + (hh ? ' ' + hh + ' 小时' : '');
}
function pad2(n){ return String(n).padStart(2, '0'); }
function bjtParts(ts){
  const d = new Date(ts * 1000 + 480 * 60000);
  return {
    date: d.getUTCFullYear() + '-' + pad2(d.getUTCMonth() + 1) + '-' + pad2(d.getUTCDate()),
    time: pad2(d.getUTCHours()) + ':' + pad2(d.getUTCMinutes()) + ':' + pad2(d.getUTCSeconds())
  };
}
function bjtDateStr(offsetDays){
  const ms = Date.now() + 480 * 60000 - (offsetDays || 0) * 86400000;
  const d = new Date(ms);
  return d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0') + '-' + String(d.getUTCDate()).padStart(2, '0');
}
function dayPrefix(dateStr){
  if (dateStr === bjtDateStr(0)) return '今天';
  if (dateStr === bjtDateStr(1)) return '昨天';
  return dateStr;
}
function fmtDateTime(ts){
  if (!ts) return '—';
  const p = bjtParts(ts);
  return dayPrefix(p.date) + ' ' + p.time;
}
function fmtAgo(sec){
  if (sec == null) return '';
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return '不到 1 分钟前';
  const m = Math.floor(sec / 60);
  if (m < 60) return m + ' 分钟前';
  const h = Math.floor(m / 60), mm = m % 60;
  if (h < 24) return h + ' 小时' + (mm ? ' ' + mm + ' 分钟' : '') + '前';
  const d = Math.floor(h / 24), hh = h % 24;
  return d + ' 天' + (hh ? ' ' + hh + ' 小时' : '') + '前';
}
function fmtDayHM(ts){
  const p = bjtParts(ts);
  return dayPrefix(p.date) + ' ' + p.time.slice(0, 5);
}
function fmtEventTime(e){
  if (!e.ts) return e.time || '';
  const age = Math.max(0, Math.floor(Date.now() / 1000 - e.ts));
  if (age >= 86400) return (e.time || '').slice(0, 16);
  const p = bjtParts(e.ts);
  return fmtAgo(age) + '（' + dayPrefix(p.date) + ' ' + p.time + '）';
}
function fmtSessionShort(dur){
  dur = Math.max(0, Math.round(dur || 0));
  if (dur < 60) return dur + ' 秒';
  const m = Math.floor(dur / 60);
  if (m < 60) return m + ' 分钟';
  const h = Math.floor(m / 60), mm = m % 60;
  return h + ' 小时' + (mm ? ' ' + mm + ' 分钟' : '');
}
let editingSec = null;
let lastState = null;
function cancelEdit(){ editingSec = null; tick(); }
function startEdit(btn){
  const sec = btn.dataset.sec;
  const cell = btn.closest('td');
  const remark = btn.dataset.remark || '';
  editingSec = sec;
  cell.innerHTML = `<div class="person"><input class="rmedit" value="${esc(remark)}" placeholder="备注（留空显示昵称）" maxlength="40" aria-label="备注"><span class="edit-actions"><button class="iconbtn rmsave" data-sec="${sec}" onclick="saveRemark(this)" title="保存" aria-label="保存">${ICON.check}</button><button class="iconbtn rmcancel" onclick="cancelEdit()" title="取消" aria-label="取消">${ICON.x}</button></span></div>`;
  const inp = cell.querySelector('input');
  inp.focus(); inp.select();
  inp.addEventListener('keydown', ev => {
    if (ev.key === 'Enter') { ev.preventDefault(); saveRemark(cell.querySelector('.rmsave')); }
    else if (ev.key === 'Escape') { ev.preventDefault(); cancelEdit(); }
  });
}
async function saveRemark(btn){
  const cell = btn.closest('td');
  const inp = cell.querySelector('input');
  const sec = btn.dataset.sec;
  const val = inp.value.trim();
  btn.disabled = true;
  try {
    const r = await fetch('/api/remark', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({sec_uid: sec, remark: val})
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) { alert(j.error || ('保存失败 HTTP ' + r.status)); btn.disabled = false; return; }
    editingSec = null;
    await tick();
  } catch (e) { alert('保存失败：' + e); btn.disabled = false; }
}
async function toggleStar(btn){
  const sec = btn.dataset.sec;
  const want = btn.dataset.starred !== '1';
  btn.disabled = true;
  try {
    const r = await fetch('/api/star', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({sec_uid: sec, starred: want})
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) { alert(j.error || ('操作失败 HTTP ' + r.status)); btn.disabled = false; return; }
    await tick();
  } catch (e) { alert('操作失败：' + e); }
  btn.disabled = false;
}
function openRecent(sec){
  if (!lastState) return;
  const u = (lastState.users || []).find(x => x.sec_uid === sec);
  if (!u) return;
  const list = u.recent_sessions || [];
  const cnt = u.recent_count || 0, secs = u.recent_seconds || 0;
  document.getElementById('modal-title').textContent = (u.name || u.nickname || '') + ' · 近24小时在线明细';
  document.getElementById('modal-sub').textContent = cnt
    ? ('共 ' + cnt + ' 次 · 累计 ' + fmtDur(secs) + ' · 在线占比 ' + (secs / 86400 * 100).toFixed(1) + '%')
    : '近24小时内没有在线记录';
  const end = lastState.now_ts || Math.floor(Date.now() / 1000);
  const start = end - 86400;
  const BUCKET = 1800, N = 48;
  const bar = document.getElementById('tl-bar');
  let html = '';
  for (let i = 0; i < N; i++) {
    const a = start + i * BUCKET, b = a + BUCKET;
    let ov = 0;
    for (const se of list) ov += Math.max(0, Math.min(se.end_ts, b) - Math.max(se.start_ts, a));
    ov = Math.min(BUCKET, Math.max(0, ov));
    const ratio = ov / BUCKET;
    const bg = ov > 0 ? `rgba(76,195,138,${(0.3 + 0.7 * ratio).toFixed(2)})` : '#252b36';
    html += `<div class="tl-seg" style="background:${bg}" data-a="${a}" data-b="${b}" data-ov="${ov}"></div>`;
  }
  bar.innerHTML = html;
  const hint = document.getElementById('tl-hint');
  hint.textContent = '点色块看时段';
  bar.querySelectorAll('.tl-seg').forEach(el => {
    const a = +el.dataset.a, b = +el.dataset.b, ov = +el.dataset.ov;
    const txt = fmtDayHM(a) + ' - ' + fmtDayHM(b) + ' · ' + (ov > 0 ? '在线 ' + fmtDur(ov) : '离线');
    el.title = txt;
    const show = () => { hint.textContent = txt; };
    el.addEventListener('mouseenter', show);
    el.addEventListener('click', show);
  });
  document.getElementById('modal-list').innerHTML = list.length ? list.map(s =>
    `<div class="msess${s.ongoing ? ' ongoing' : ''}"><span class="mt">${esc(fmtDateTime(s.start_ts))} - ${s.ongoing ? '至今' : esc(fmtDateTime(s.end_ts))}</span><span class="md">${esc(fmtDur(s.duration))}</span></div>`
  ).join('') : '<div class="modal-empty">近24小时内没有在线记录</div>';
  document.getElementById('modal').classList.add('show');
}
function closeModal(){ document.getElementById('modal').classList.remove('show'); }
document.addEventListener('keydown', ev => { if (ev.key === 'Escape') { closeModal(); closeHideModal(); closeHiddenList(); } });
let hideSec = null;
function openHide(sec){
  if (!lastState) return;
  const u = (lastState.users || []).find(x => x.sec_uid === sec);
  if (!u) return;
  hideSec = sec;
  document.getElementById('hide-title').textContent = '隐藏「' + (u.name || u.nickname || '') + '」';
  document.getElementById('hide-mode').value = 'until_online';
  document.getElementById('hide-modal').classList.add('show');
}
function closeHideModal(){
  document.getElementById('hide-modal').classList.remove('show');
  hideSec = null;
}
async function confirmHide(){
  if (!hideSec) return;
  const val = document.getElementById('hide-mode').value;
  const payload = {sec_uid: hideSec};
  if (val === 'until_online') payload.mode = 'until_online';
  else { payload.mode = 'days'; payload.days = parseInt(val, 10); }
  try {
    const r = await fetch('/api/hide', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) { alert(j.error || ('隐藏失败 HTTP ' + r.status)); return; }
    closeHideModal();
    await tick();
  } catch (e) { alert('隐藏失败：' + e); }
}
function hiddenDesc(h){
  if (h.mode === 'until_online') return '下次上线后自动恢复';
  const now = (lastState && lastState.now_ts) || Math.floor(Date.now() / 1000);
  const left = Math.max(1, Math.ceil(((h.until || 0) - now) / 86400));
  return (h.days || left) + ' 天内不显示 · 剩余 ' + left + ' 天';
}
function renderHiddenList(){
  const el = document.getElementById('hidden-list');
  const list = (lastState && lastState.hidden) || [];
  if (!list.length) { el.innerHTML = '<div class="modal-empty">暂无隐藏的好友</div>'; return; }
  el.innerHTML = list.map(h => `<div class="hrow"><div><span class="hname">${esc(h.name)}</span><span class="hdesc">${esc(hiddenDesc(h))}</span></div><button class="btn ghost sm" onclick="unhideUser('${esc(h.sec_uid)}')">恢复显示</button></div>`).join('');
}
function openHiddenList(){ renderHiddenList(); document.getElementById('hidden-modal').classList.add('show'); }
function closeHiddenList(){ document.getElementById('hidden-modal').classList.remove('show'); }
async function unhideUser(sec){
  try {
    const r = await fetch('/api/unhide', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({sec_uid: sec})});
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) { alert(j.error || ('恢复失败 HTTP ' + r.status)); return; }
    await tick();
    if (document.getElementById('hidden-modal').classList.contains('show')) {
      renderHiddenList();
      if (!((lastState && lastState.hidden) || []).length) closeHiddenList();
    }
  } catch (e) { alert('恢复失败：' + e); }
}
function renderRows(users){
  document.getElementById('rows').innerHTML = users.map(u => {
    const sec = esc(u.sec_uid || '');
    const online = !!u.online, starred = !!u.starred;
    const status = online
      ? '<span class="status on"><i class="dot on"></i>在线</span>'
      : '<span class="status off"><i class="dot"></i>离线</span>';
    const display = u.name || u.nickname || '';
    let tip = display;
    if (u.remark && u.nickname && u.nickname !== display) tip += `（原昵称：${u.nickname}）`;
    let info;
    if (online) {
      info = `<span class="mainline dur">已在线 ${esc(fmtDur(u.online_seconds || 0))}</span><span class="subline">${esc(fmtDateTime(u.since_ts))} 上线</span>`;
    } else if (u.last_active_ts) {
      info = `<span class="mainline">${esc(fmtAgo(u.last_active_age))}</span><span class="subline">最近活跃 · ${esc(fmtDateTime(u.last_active_ts))}</span>`;
    } else {
      info = '<span class="mainline muted">未知</span>';
    }
    const rCnt = u.recent_count || 0, rSec = u.recent_seconds || 0;
    const recentTxt = (rCnt || rSec)
      ? `<span class="mainline dur">${esc(fmtDur(rSec))}</span><span class="subline">${rCnt} 次${ICON.chev}</span>`
      : '<span class="mainline muted">—</span><span class="subline">0 次</span>';
    return `<tr class="${starred ? 'starred' : ''}">
      <td class="nmcell"><div class="person">
        <button class="iconbtn starbtn ${starred ? 'on' : ''}" data-sec="${sec}" data-starred="${starred ? '1' : '0'}" onclick="toggleStar(this)" title="${starred ? '取消特别关注' : '特别关注'}" aria-label="${starred ? '取消特别关注' : '特别关注'}" aria-pressed="${starred ? 'true' : 'false'}">${ICON.star}</button>
        <span class="nmtext" title="${esc(tip)}">${esc(display)}</span>
        <button class="iconbtn editbtn" data-sec="${sec}" data-remark="${esc(u.remark || '')}" onclick="startEdit(this)" title="编辑备注" aria-label="编辑备注">${ICON.pencil}</button>
      </div></td>
      <td class="status-cell">${status}</td>
      <td class="info-cell"><div class="info">${info}</div></td>
      <td class="r24-cell"><button class="r24" data-sec="${sec}" onclick="openRecent(this.dataset.sec)" title="查看近24小时在线明细"><span class="r24-label">近24小时</span>${recentTxt}</button></td>
    </tr>`;
  }).join('');
}
function evHtml(e){
  const pinned = !!e.pinned;
  const online = e.type === 'online';
  const label = online ? '上线' : '下线';
  const durTxt = (!online && e.duration != null) ? ('本次共计上线 ' + fmtSessionShort(e.duration)) : '';
  return `<div class="ev${pinned ? ' pinned' : ''}">
    <span class="ev-type"><i class="dot${online ? ' on' : ''}"></i>${label}</span>
    <span class="ev-name${pinned ? ' star' : ''}" title="${esc(e.name)}">${pinned ? ICON.star : ''}${esc(e.name)}</span>
    <span class="ev-time mono">${esc(fmtEventTime(e))}</span>
    ${durTxt ? `<span class="ev-dur">${esc(durTxt)}</span>` : ''}
  </div>`;
}
function renderEvents(events){
  const el = document.getElementById('events');
  if (!events.length) { el.innerHTML = '<div class="empty">暂无上下线记录</div>'; return; }
  const pinned = events.filter(e => e.pinned);
  const normal = events.filter(e => !e.pinned);
  let html = '';
  if (pinned.length) html += '<div class="events-pinned">' + pinned.map(evHtml).join('') + '</div>';
  if (normal.length) html += '<div class="events-scroll">' + normal.map(evHtml).join('') + '</div>';
  el.innerHTML = html;
}
async function tick(){
  try {
    const r = await fetch('/api/state', {cache:'no-store'});
    if (r.status === 401) { location.href = '/'; return; }
    const d = await r.json();
    lastState = d;
    document.getElementById('online').textContent = d.online_count;
    document.getElementById('total').textContent = d.total;
    document.getElementById('lastpoll').textContent = d.last_poll_text || '—';
    document.getElementById('err').textContent = d.error ? ('错误：' + d.error) : '';
    document.getElementById('sub').textContent = '自动刷新 · 更新于 ' + d.updated_at;
    const hb = document.getElementById('hidden-bar');
    if (d.hidden_count > 0) {
      hb.hidden = false;
      hb.innerHTML = `<span>已隐藏 ${d.hidden_count} 位好友</span><button class="linkbtn" onclick="openHiddenList()">管理</button>`;
    } else {
      hb.hidden = true;
      hb.innerHTML = '';
    }
    if (document.getElementById('hidden-modal').classList.contains('show')) renderHiddenList();
    const editing = !!editingSec;
    if (!editing) renderRows(d.users || []);
    renderEvents(d.events || []);
  } catch (e) { document.getElementById('err').textContent = '看板服务未连接'; }
}
(function(){
  const rowsEl = document.getElementById('rows');
  let lpTimer = null, lpStart = null;
  const cancelLp = () => { if (lpTimer) { clearTimeout(lpTimer); lpTimer = null; } };
  rowsEl.addEventListener('pointerdown', ev => {
    if (ev.pointerType === 'mouse' && ev.button !== 0) return;
    if (ev.target.closest('button,input,select,a,textarea')) return;
    const tr = ev.target.closest('tr'); if (!tr) return;
    const st = tr.querySelector('.starbtn'); if (!st) return;
    lpStart = {x: ev.clientX, y: ev.clientY};
    cancelLp();
    lpTimer = setTimeout(() => { lpTimer = null; openHide(st.dataset.sec); }, 550);
  });
  rowsEl.addEventListener('pointermove', ev => {
    if (!lpTimer || !lpStart) return;
    if (Math.hypot(ev.clientX - lpStart.x, ev.clientY - lpStart.y) > 10) cancelLp();
  });
  rowsEl.addEventListener('pointerup', cancelLp);
  rowsEl.addEventListener('pointercancel', cancelLp);
  rowsEl.addEventListener('pointerleave', cancelLp);
  window.addEventListener('pointerup', cancelLp);
  window.addEventListener('pointercancel', cancelLp);
  rowsEl.addEventListener('contextmenu', ev => {
    if (ev.target.closest('button,input,select,a,textarea')) return;
    const tr = ev.target.closest('tr'); if (!tr) return;
    const st = tr.querySelector('.starbtn'); if (!st) return;
    ev.preventDefault();
    if (!document.getElementById('hide-modal').classList.contains('show')) openHide(st.dataset.sec);
  });
})();
tick(); setInterval(tick, 15000);
</script>
</body></html>"""


WEBMANIFEST = json.dumps(
    {
        "id": "/",
        "name": "抖音在线监控",
        "short_name": "在线监控",
        "description": "抖音好友在线状态监控看板",
        "lang": "zh-CN",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#0f1115",
        "theme_color": "#0f1115",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
        ],
    },
    ensure_ascii=False,
    indent=2,
)

DASH_PASSWORD = ""
DASH_TOKEN = ""
_CONFIG_LOCK = threading.Lock()


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body, content_type, extra_headers=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        if not DASH_PASSWORD:
            return True
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "dy_auth" and hmac.compare_digest(v, DASH_TOKEN):
                return True
        return False

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/manifest.webmanifest":
            self._send(200, WEBMANIFEST, "application/manifest+json; charset=utf-8")
            return
        if path in ICON_PATHS:
            fp = ASSETS_DIR / path.lstrip("/")
            if fp.is_file():
                self._send(200, fp.read_bytes(), "image/png")
            else:
                self.send_response(404)
                self.end_headers()
            return
        if path.startswith("/api/state"):
            if not self._authorized():
                self._send(401, '{"error":"unauthorized"}', "application/json; charset=utf-8")
                return
            body = json.dumps(build_dashboard(load_state(), load_config()), ensure_ascii=False)
            self._send(200, body, "application/json; charset=utf-8")
        elif path in ("/", "/index.html"):
            if not self._authorized():
                self._send(200, login_page(), "text/html; charset=utf-8")
                return
            self._send(200, DASHBOARD_HTML, "text/html; charset=utf-8")
        elif path == "/logout":
            self._send(302, "", "text/html; charset=utf-8", [("Location", "/"),
                       ("Set-Cookie", "dy_auth=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")])
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path in ("/api/remark", "/api/star", "/api/hide", "/api/unhide"):
            if not self._authorized():
                self._send(401, '{"ok":false,"error":"unauthorized"}', "application/json; charset=utf-8")
                return
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(n, 8192)).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw) if raw else {}
            except Exception:
                self._send(400, '{"ok":false,"error":"invalid json"}', "application/json; charset=utf-8")
                return
            if path == "/api/remark":
                ok, msg = set_remark(data.get("sec_uid"), data.get("remark"))
                key, val = "name", msg
            elif path == "/api/star":
                ok, msg = set_star(data.get("sec_uid"), bool(data.get("starred")))
                key, val = "starred", bool(data.get("starred"))
            elif path == "/api/hide":
                ok, msg = set_hidden(data.get("sec_uid"), data.get("mode"), data.get("days"))
                key, val = "hidden", bool(ok)
            else:
                ok, msg = unhide_user(data.get("sec_uid"))
                key, val = "hidden", False
            if ok:
                body = json.dumps({"ok": True, key: val}, ensure_ascii=False)
                self._send(200, body, "application/json; charset=utf-8")
            else:
                body = json.dumps({"ok": False, "error": msg}, ensure_ascii=False)
                self._send(400, body, "application/json; charset=utf-8")
            return

        if path != "/login":
            self.send_response(404)
            self.end_headers()
            return
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(n, 4096)).decode("utf-8", errors="replace")
        form = parse.parse_qs(raw)
        pw = (form.get("password") or [""])[0]

        if not DASH_PASSWORD or hmac.compare_digest(pw, DASH_PASSWORD):
            self._send(302, "", "text/html; charset=utf-8", [
                ("Location", "/"),
                ("Set-Cookie", f"dy_auth={DASH_TOKEN}; Path=/; Max-Age=86400; HttpOnly; SameSite=Lax"),
            ])
        else:
            self._send(401, login_page("密码不对"), "text/html; charset=utf-8")


LOGIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>输入密码</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">
<meta name="theme-color" content="#0f1115">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="在线监控">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<style>
  :root{color-scheme:dark;--bg:#0f1115;--surface:#15181e;--surface-2:#1b1f27;--line:rgba(232,237,246,.08);--line-strong:rgba(232,237,246,.16);--text:#e8ebf1;--muted:#7a8394;--red:#e5484d;--sans:"PingFang SC","Microsoft YaHei UI","Microsoft YaHei","Noto Sans SC",system-ui,sans-serif}
  *{box-sizing:border-box}
  html,body{margin:0}
  body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;background:var(--bg);color:var(--text);font:14px/1.6 var(--sans);-webkit-font-smoothing:antialiased}
  .box{width:100%;max-width:340px;background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px 28px 24px}
  h1{font-size:18px;font-weight:600;margin:0;line-height:1.4}
  p{font-size:12px;color:var(--muted);margin:4px 0 20px}
  label{display:block;font-size:12px;color:var(--muted);margin-bottom:6px}
  input{width:100%;height:40px;padding:0 12px;border:1px solid var(--line-strong);border-radius:8px;background:var(--surface-2);color:var(--text);font-size:14px;outline:none}
  input::placeholder{color:var(--muted)}
  input:focus{border-color:rgba(232,237,246,.38)}
  button{width:100%;height:40px;margin-top:14px;border:0;border-radius:8px;background:#e8ebf1;color:#121418;font-size:14px;font-weight:500;cursor:pointer;transition:background-color .14s}
  button:hover{background:#d7dbe4}
  .err{min-height:18px;font-size:12px;color:var(--red);margin-top:10px}
  :focus-visible{outline:2px solid rgba(232,237,246,.5);outline-offset:2px}
</style>
</head>
<body>
<form class="box" method="post" action="/login">
  <h1>输入密码</h1>
  <p>查看在线状态面板</p>
  <label for="pw">访问密码</label>
  <input id="pw" type="password" name="password" placeholder="密码" autofocus autocomplete="current-password">
  <button type="submit">进入看板</button>
  <div class="err">{{ERROR}}</div>
</form>
</body></html>"""


def login_page(error=""):
    return LOGIN_HTML.replace("{{ERROR}}", error)


def lan_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    def is_lan(ip):
        return ip.startswith("192.168.") or ip.startswith("10.") or bool(re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip))
    return sorted([ip for ip in ips if is_lan(ip)], key=lambda x: (not x.startswith("192.168."), x))


def start_dashboard(host, preferred_port, password=""):
    global DASH_PASSWORD, DASH_TOKEN
    DASH_PASSWORD = password or ""
    DASH_TOKEN = secrets.token_urlsafe(24)
    for port in range(int(preferred_port), int(preferred_port) + 10):
        try:
            srv = http.server.ThreadingHTTPServer((host, port), DashboardHandler)
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            return srv, port
        except OSError:
            continue
    return None, None


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
_LOCK_FH = None


def _ensure_std_streams():
    """pythonw 启动时 stdout/stderr 为 None，重定向到 data/monitor.log。"""
    if sys.stdout is None or sys.stderr is None:
        try:
            logf = open(DATA / "monitor.log", "a", encoding="utf-8", buffering=1)
        except Exception:
            return
        if sys.stdout is None:
            sys.stdout = logf
        if sys.stderr is None:
            sys.stderr = logf


def _acquire_single_instance():
    """防止计划任务和手动启动同时跑两份（否则两份轮询 + 看板端口漂移）。"""
    global _LOCK_FH
    try:
        fh = open(DATA / "monitor.lock", "a+")
        fh.seek(0)
        fh.write("lock" + chr(10))
        fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                fh.close()
                return False
        _LOCK_FH = fh
        return True
    except Exception:
        return True


def cmd_run(args):
    _ensure_std_streams()
    cfg = load_config()
    if args.once:
        state = load_state()
        friends = load_json(FRIENDS_PATH, [])
        if not isinstance(friends, list):
            friends = []
        try:
            users = poll_once(cfg, state, friends)
            state["error"] = ""
            save_json(STATE_PATH, state)
            save_json(DASHBOARD_PATH, build_dashboard(state, cfg))
            online = [u["name"] for u in users.values() if u.get("online")]
            print(f"[{now_bjt_text()}] 采样完成：{len(users)} 人，在线 {len(online)} 人"
                  + ("：" + "、".join(online) if online else ""))
            return 0
        except Exception as exc:
            state["error"] = str(exc)
            save_json(STATE_PATH, state)
            eprint(f"[{now_bjt_text()}] 采样失败：{exc}")
            return 1

    host = str(cfg.get("host", "127.0.0.1") or "127.0.0.1")
    password = str(cfg.get("dashboard_password", "") or "")
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not password:
        print("警告：host 不是回环地址但没有设置 dashboard_password，为安全起见改回 127.0.0.1")
        host = "127.0.0.1"
        loopback = True

    if not _acquire_single_instance():
        eprint("已有监控实例在运行，本次启动忽略（避免重复轮询）")
        return 0

    srv, port = start_dashboard(host, cfg.get("port", 18990), password)
    if srv:
        print(f"看板（本机）：http://127.0.0.1:{port}/")
        if not loopback:
            if host in ("0.0.0.0", "::", ""):
                for ip in lan_ips():
                    print(f"看板（局域网）：http://{ip}:{port}/" + ("（需要密码）" if password else ""))
            else:
                print(f"看板（局域网）：http://{host}:{port}/" + ("（需要密码）" if password else ""))
    else:
        eprint("看板端口都被占用，仍继续轮询（不开看板）")

    state = load_state()
    friends = load_json(FRIENDS_PATH, [])
    if not isinstance(friends, list):
        friends = []

    interval = max(30, int(cfg.get("interval_seconds", 60)))
    print(f"开始轮询，每 {interval} 秒一次；Ctrl+C 停止")
    next_run = time.time()
    try:
        while True:
            try:
                cfg = load_config()          # 看板改了 config.json（备注/targets 等）下一轮直接生效
                interval = max(30, int(cfg.get("interval_seconds", 60)))
                users = poll_once(cfg, state, friends)
                _changed, cfg = cleanup_hidden(state)
                save_json(STATE_PATH, state)
                save_json(DASHBOARD_PATH, build_dashboard(state, cfg))
                online = [u["name"] for u in users.values() if u.get("online")]
                print(f"[{now_bjt_text()}] 在线 {len(online)}/{len(users)}"
                      + ("：" + "、".join(online) if online else ""))
            except Exception as exc:
                state["error"] = str(exc)
                try:
                    save_json(STATE_PATH, state)
                    save_json(DASHBOARD_PATH, build_dashboard(state, cfg))
                except Exception:
                    pass
                eprint(f"[{now_bjt_text()}] 采样失败：{exc}")
            # 固定节拍：下一次 = 本次计划时刻 + interval，减少长期漂移
            next_run += interval
            now2 = time.time()
            if next_run <= now2:
                next_run = now2 + interval
            time.sleep(max(0.0, next_run - time.time()))
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        if srv:
            srv.shutdown()
    return 0


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def cmd_rebuild(args):
    """按当前规则从 observations 重建 sessions/events，并同步 state.json。"""
    cfg = load_config()
    hold = int(cfg.get("online_hold_seconds", 200))
    con = db_connect()
    finals, all_events = rebuild_history(con, hold)

    state = load_state()
    targets = {t["sec_uid"]: t for t in build_targets(cfg, load_json(FRIENDS_PATH, []))}
    users = {}
    for sec, f in finals.items():
        tg = targets.get(sec) or {}
        users[sec] = {
            "name": tg.get("name") or f["name"],
            "nickname": tg.get("nickname") or f["name"],
            "remark": tg.get("remark") or "",
            "sec_uid": sec,
            "online": bool(f["online"]),
            "since": f["since"],
            "last_active": f["last_active"],
            "last_poll": f["last_poll"],
            "last_online_detect": f["last_online_detect"] if f["online"] else 0,
            "pending_offline_ts": f["pending_offline_ts"] if f["online"] else 0,
        }
    state["users"] = users
    state["events"] = [
        {"time": _bj_text(ts), "ts": ts, "name": name, "type": kind, "last_active": int(lat or 0),
         "sec_uid": sec, "duration": int(dur or 0)}
        for ts, sec, name, kind, lat, dur in sorted(all_events, key=lambda x: x[0], reverse=True)[:500]
    ]
    state["online_window_seconds"] = 60
    state["online_hold_seconds"] = hold
    save_json(STATE_PATH, state)
    save_json(DASHBOARD_PATH, build_dashboard(state, cfg))
    con.commit()
    n_sessions = con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    n_events = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    print(f"已按 hold={hold}s 重建：{len(finals)} 个好友，{n_sessions} 段在线时段，{n_events} 个上下线事件")
    con.close()
    return 0


def cmd_stats(args):
    con = db_connect()
    db_backfill_from_csv(con)
    con.commit()
    obs = con.execute("SELECT COUNT(*), MIN(ts), MAX(ts) FROM observations").fetchone()
    sess = con.execute("SELECT COUNT(*), SUM(CASE WHEN ongoing=1 THEN 1 ELSE 0 END) FROM sessions").fetchone()
    print(f"采样记录: {obs[0]} 条"
          + (f"（{_bj_text(obs[1])} ~ {_bj_text(obs[2])}）" if obs[0] else ""))
    print(f"在线时段: {sess[0]} 段，其中进行中 {int(sess[1] or 0)} 段"
          f"（命中窗口 {load_config().get('online_window_seconds', 60)}s / 容忍 {load_config().get('online_hold_seconds', 200)}s）")
    rows = con.execute(
        "SELECT name, start_bj, end_bj, duration_sec, ongoing FROM sessions ORDER BY start_ts DESC LIMIT ?",
        (args.limit,),
    ).fetchall()
    if rows:
        print("\n最近在线时段（检测时间，±1 分钟）：")
        print(f"{'好友':<18} {'上线(检测)':<20} {'下线(检测)':<20} {'时长':>10} 状态")
        for name, sb, eb, dur, og in rows:
            dur = int(dur)
            dur_s = f"{dur // 60}分{dur % 60}秒"
            print(f"{name:<18} {sb:<20} {eb:<20} {dur_s:>10} {'进行中' if og else ''}")
    con.close()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="抖音好友在线状态监控（本地版，无浏览器）")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("set-session", help="手动输入并保存 sessionid（不回显）")
    p.set_defaults(func=cmd_set_session)

    p = sub.add_parser("parse-curl", help="解析 Edge 复制出来的 cURL 文件并保存模板")
    p.add_argument("file", help="cURL 文本文件路径")
    p.set_defaults(func=cmd_parse_curl)

    p = sub.add_parser("probe", help="校验 sessionid 是否有效")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("friends", help="用抓到的模板拉取一次好友列表")
    p.set_defaults(func=cmd_friends)

    p = sub.add_parser("run", help="开始轮询（默认带本地看板）")
    p.add_argument("--once", action="store_true", help="只采样一次就退出")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("stats", help="查看 monitor.db 里的采样与上下线时段统计")
    p.add_argument("--limit", type=int, default=20, help="显示最近多少个在线时段")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("rebuild", help="按当前规则从 observations 重建 sessions/events（并同步 state.json）")
    p.set_defaults(func=cmd_rebuild)

    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    try:
        return args.func(args)
    except RuntimeError as exc:
        eprint(str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
