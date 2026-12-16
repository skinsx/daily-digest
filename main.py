#!/usr/bin/env python3
"""daily-digest

抓取 RSS -> 去重 -> LLM 筛选摘要 -> 推送到飞书 / 钉钉 / 企业微信。

- 每日简报：每天定时把"值得知道的几条"推到群里
- 每周回顾：每周日额外推一条本周精选

用法：
    python main.py                 # 每日简报；周日会顺带发周报
    python main.py --dry-run       # 只打印不推送
    python main.py --daily         # 只跑每日
    python main.py --weekly        # 只跑每周
    python main.py --force-weekly  # 每日 + 周报
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import requests
import yaml
from openai import OpenAI

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FEEDS_FILE = os.path.join(BASE_DIR, "feeds.yaml")
SEEN_FILE = os.path.join(BASE_DIR, "seen.json")
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")

# ---------- 可调参数（均可用环境变量覆盖）----------
TZ = timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET", "8"))))
MAX_PER_FEED = int(os.environ.get("MAX_PER_FEED", "8"))   # 每个源最多取几条
MAX_AGE_HOURS = int(os.environ.get("MAX_AGE_HOURS", "48"))  # 只保留多少小时内发布的
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "8"))     # 每日简报最多几条
WEEKLY_LIMIT = int(os.environ.get("WEEKLY_LIMIT", "10"))  # 周报最多几条
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))        # 去重/历史保留天数
UA = "Mozilla/5.0 (compatible; daily-digest/1.0)"


def now_local() -> datetime:
    return datetime.now(TZ)


def today_str() -> str:
    return now_local().date().isoformat()


# ---------- 状态读写 ----------

def _load_json(path: str, default: Any) -> Any:
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return default


def _save_json(path: str, data: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_seen() -> dict[str, str]:
    """seen: {item_id: 首次推送日期}，用于跨天去重。"""
    return _load_json(SEEN_FILE, {})


def save_seen(seen: dict[str, str]) -> None:
    cutoff = (now_local().date() - timedelta(days=KEEP_DAYS)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    _save_json(SEEN_FILE, seen)


def load_history() -> list[dict]:
    return _load_json(HISTORY_FILE, [])


def append_history(date_str: str, items: list[dict]) -> None:
    history = load_history()
    for it in items:
        history.append({
            "date": date_str,
            "title": it["title"],
            "link": it["link"],
            "source": it.get("source", ""),
            "why": it.get("why", ""),
        })
    cutoff = (now_local().date() - timedelta(days=KEEP_DAYS)).isoformat()
    history = [h for h in history if h.get("date", "") >= cutoff]
    _save_json(HISTORY_FILE, history)


# ---------- 抓取 ----------

def load_feeds() -> list[dict]:
    with open(FEEDS_FILE, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    feeds = data.get("feeds") or []
    if not feeds:
        raise SystemExit("feeds.yaml 里没有配置任何 feeds")
    return feeds


def fetch_feed(url: str):
    try:
        resp = requests.get(url, headers={"User-Agent": UA}, timeout=20)
        resp.raise_for_status()
        return feedparser.parse(resp.content)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 直接抓取失败，回退 feedparser: {url} ({exc})")
        return feedparser.parse(url)


def entry_time(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
    return None


def item_id(entry) -> str:
    key = entry.get("link") or entry.get("id") or entry.get("title", "")
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def fetch_all(feeds: list[dict]) -> list[dict]:
    items: list[dict] = []
    now_utc = datetime.now(timezone.utc)
    for feed in feeds:
        url = feed["url"]
        limit = int(feed.get("limit", MAX_PER_FEED))
        parsed = fetch_feed(url)
        entries = parsed.entries[:limit]
        if not entries:
            print(f"[warn] 没有条目: {url}")
            continue
        source = feed.get("name") or parsed.feed.get("title") or url
        for entry in entries:
            ts = entry_time(entry)
            if ts and now_utc - ts > timedelta(hours=MAX_AGE_HOURS):
                continue
            summary = re.sub(r"<[^>]+>", " ", entry.get("summary", ""))
            summary = re.sub(r"\s+", " ", summary).strip()
            items.append({
                "source": source,
                "title": (entry.get("title") or "").strip(),
                "link": entry.get("link", ""),
                "summary": summary[:400],
                "id": item_id(entry),
            })
    return items


def pick_new(items: list[dict], seen: dict[str, str]) -> list[dict]:
    fresh: list[dict] = []
    stamp = today_str()
    for it in items:
        if not it["title"] or not it["link"]:
            continue
        if it["id"] in seen:
            continue
        seen[it["id"]] = stamp
        fresh.append(it)
    return fresh


# ---------- LLM ----------

def get_client() -> OpenAI | None:
    base = os.environ.get("LLM_BASE_URL")
    key = os.environ.get("LLM_API_KEY")
    if not base or not key:
        return None
    return OpenAI(base_url=base, api_key=key)


def chat_json(client: OpenAI, prompt: str) -> list:
    model = os.environ.get("LLM_MODEL", "glm-4-flash")
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3,
    )
    text = resp.choices[0].message.content or ""
    match = re.search(r"\[.*\]", text, re.S)
    if not match:
        return []
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return []


def summarize_daily(items: list[dict]) -> list[dict]:
    client = get_client()
    if client is None:
        print("[warn] 未配置 LLM，直接取前 N 条（仅用于调试）")
        return [{**it, "why": ""} for it in items[:DAILY_LIMIT]]

    listing = "\n".join(
        f"[{i}] ({it['source']}) {it['title']}\n{it['summary'][:150]}"
        for i, it in enumerate(items)
    )
    prompt = (
        f"你是我的信息助理。下面是过去一段时间抓到的 {len(items)} 条新内容。\n"
        f"请挑出最多 {DAILY_LIMIT} 条最值得我关注的：优先 AI/科技重要进展、影响大的新闻、"
        "我关注的博主有实质内容的更新；去掉重复和低价值内容。\n"
        '用中文输出 JSON 数组，每项形如 {"i": 原始编号, "why": "一句话说明为什么值得看"}，'
        "不要输出 JSON 以外的任何内容。\n\n"
        f"{listing}"
    )
    picked: list[dict] = []
    for row in chat_json(client, prompt):
        try:
            idx = int(row["i"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= idx < len(items):
            picked.append({**items[idx], "why": str(row.get("why", ""))[:80]})
    return picked[:DAILY_LIMIT]


def summarize_weekly(entries: list[dict]) -> list[dict]:
    uniq: list[dict] = []
    seen_links: set[str] = set()
    for e in entries:
        if e["link"] in seen_links:
            continue
        seen_links.add(e["link"])
        uniq.append(e)

    client = get_client()
    if client is None:
        return uniq[:WEEKLY_LIMIT]

    listing = "\n".join(
        f"[{i}] ({e['source']}) {e['title']}" + (f" —— {e['why']}" if e.get("why") else "")
        for i, e in enumerate(uniq)
    )
    prompt = (
        f"下面是本周推送过的 {len(uniq)} 条内容。请挑出最值得回顾的 {WEEKLY_LIMIT} 条，"
        "优先能串成主线、有长期价值的内容，而不是碎片新闻。\n"
        '用中文输出 JSON 数组，每项形如 {"i": 原始编号, "why": "一句话回顾价值"}，'
        "不要输出 JSON 以外的任何内容。\n\n"
        f"{listing}"
    )
    picked: list[dict] = []
    for row in chat_json(client, prompt):
        try:
            idx = int(row["i"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= idx < len(uniq):
            picked.append({**uniq[idx], "why": str(row.get("why", ""))[:80]})
    return picked[:WEEKLY_LIMIT]


# ---------- 推送 ----------

def detect_platform(url: str) -> str:
    if "feishu" in url or "larksuite" in url:
        return "feishu"
    if "dingtalk" in url:
        return "dingtalk"
    if "qyapi.weixin" in url:
        return "wecom"
    return "generic"


def build_markdown(title: str, subtitle: str, items: list[dict]) -> str:
    lines = [f"### {title}"]
    if subtitle:
        lines.append(f"> {subtitle}")
    for idx, it in enumerate(items, 1):
        lines.append("")
        lines.append(f"**{idx}. [{it['title']}]({it['link']})**")
        meta = "｜".join(x for x in (it.get("source"), it.get("why")) if x)
        if meta:
            lines.append(meta)
    return "\n".join(lines)


def build_feishu_card(title: str, subtitle: str, items: list[dict], template: str) -> dict:
    elements: list[dict] = []
    if subtitle:
        elements.append({"tag": "markdown", "content": f"<font color='grey'>{subtitle}</font>"})
        elements.append({"tag": "hr"})
    for idx, it in enumerate(items, 1):
        content = f"**{idx}. [{it['title']}]({it['link']})**"
        meta = "｜".join(x for x in (it.get("source"), it.get("why")) if x)
        if meta:
            content += f"\n<font color='grey'>{meta}</font>"
        elements.append({"tag": "markdown", "content": content})
        if idx < len(items):
            elements.append({"tag": "hr"})
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        },
    }


def sign_dingtalk(url: str, secret: str) -> str:
    timestamp = str(round(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={timestamp}&sign={sign}"


def push(title: str, subtitle: str, items: list[dict],
         template: str = "blue", dry_run: bool = False) -> None:
    url = os.environ.get("WEBHOOK_URL", "").strip()
    platform = detect_platform(url)

    if platform == "feishu":
        payload = build_feishu_card(title, subtitle, items, template)
    elif platform == "dingtalk":
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": build_markdown(title, subtitle, items)},
        }
    elif platform == "wecom":
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": build_markdown(title, subtitle, items)},
        }
    else:
        payload = {"text": build_markdown(title, subtitle, items)}

    if dry_run or not url:
        print("[dry-run] 不实际推送，内容如下：")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if platform == "dingtalk":
        secret = os.environ.get("DINGTALK_SECRET")
        if secret:
            url = sign_dingtalk(url, secret)

    try:
        resp = requests.post(url, json=payload, timeout=20)
        print(f"[push] {platform} -> {resp.status_code} {resp.text[:300]}")
        resp.raise_for_status()
        if "application/json" in resp.headers.get("content-type", ""):
            body = resp.json()
            if body.get("errcode") not in (None, 0):
                raise RuntimeError(f"推送被拒绝: {body}")
    except requests.RequestException as exc:
        print(f"[error] 推送失败: {exc}")
        raise


# ---------- 主流程 ----------

def run_daily(dry_run: bool = False) -> None:
    feeds = load_feeds()
    seen = load_seen()
    items = fetch_all(feeds)
    fresh = pick_new(items, seen)
    print(f"[daily] 抓取 {len(items)} 条，新增 {len(fresh)} 条")

    if not fresh:
        if not dry_run:
            save_seen(seen)
        if os.environ.get("PUSH_EMPTY") == "1":
            push("📭 今日无更新", "所有信息源今天都没有新内容", [], "grey", dry_run)
        return

    picked = summarize_daily(fresh)
    if not picked:
        print("[daily] LLM 没有选出内容，跳过")
        if not dry_run:
            save_seen(seen)
        return

    date_str = today_str()
    push(f"📰 每日简报 · {date_str}", f"共 {len(picked)} 条 · {now_local():%H:%M}",
         picked, "blue", dry_run)
    if not dry_run:
        append_history(date_str, picked)
        save_seen(seen)


def run_weekly(dry_run: bool = False) -> None:
    history = load_history()
    cutoff = (now_local().date() - timedelta(days=7)).isoformat()
    recent = [h for h in history if h.get("date", "") >= cutoff]
    print(f"[weekly] 最近 7 天共 {len(recent)} 条")
    if not recent:
        print("[weekly] 没有可回顾的内容")
        return

    picked = summarize_weekly(recent)
    if not picked:
        return
    push(f"🗓 本周回顾 · {cutoff} → {today_str()}",
         f"从本周 {len(recent)} 条中精选 {len(picked)} 条",
         picked, "turquoise", dry_run)


def main() -> None:
    parser = argparse.ArgumentParser(description="每日/每周信息简报")
    parser.add_argument("--dry-run", action="store_true", help="只打印不推送")
    parser.add_argument("--daily", action="store_true", help="只跑每日简报")
    parser.add_argument("--weekly", action="store_true", help="只跑每周回顾")
    parser.add_argument("--force-weekly", action="store_true", help="跑完每日再生成周报")
    args = parser.parse_args()

    force_weekly = args.force_weekly or os.environ.get("FORCE_WEEKLY") == "1"

    if args.weekly and not args.daily:
        run_weekly(args.dry_run)
        return

    run_daily(args.dry_run)

    is_sunday = now_local().weekday() == 6
    if force_weekly or (is_sunday and not args.daily):
        run_weekly(args.dry_run)


if __name__ == "__main__":
    main()
