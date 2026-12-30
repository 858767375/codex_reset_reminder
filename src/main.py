"""监控 Tibo 发布的 X 主帖和引用帖，并推送译文。"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).parent))

from feishu_pusher import push as feishu_push
from wechat_pusher import push as wechat_push


TIBO_ID = "1953337039510003712"
FX_API = "https://api.fxtwitter.com/2"
PUBLIC_TIMELINE_BACKUP = "https://codex-reset.com/api/feed"
HEADERS = {"User-Agent": "codex_reset_reminder/1.0 (+https://github.com/858767375/codex_reset_reminder)"}
SENT_FILE = Path(__file__).parent / "sent_tweets.json"
BEIJING = timezone(timedelta(hours=8))
MAX_PAGES = 8
POSTS_PER_NOTIFICATION = 8
POST_KINDS = {"发帖", "引用"}


def contains_reset(tweet: dict) -> bool:
    return "reset" in tweet.get("summary", "").lower()


def read_timeline_page(cursor: str | None) -> dict:
    params = {"count": 20}
    if cursor:
        params["cursor"] = cursor
    for handle in ("thsottiaux", f"id:{TIBO_ID}"):
        if handle != "thsottiaux":
            params["with_replies"] = 1
        try:
            result = requests.get(
                f"{FX_API}/profile/{handle}/statuses", params=params,
                headers=HEADERS, timeout=15,
            )
            result.raise_for_status()
            page = result.json()
            if page.get("code") != 200 or not isinstance(page.get("results"), list):
                raise ValueError("公开时间线响应格式异常")
            return page
        except (requests.RequestException, ValueError) as exc:
            if handle != "thsottiaux":
                raise
            print(f"[WARN] 时间线首次请求失败，重试一次：{exc}", flush=True)


def read_backup_timeline(start_id: int, known: set[str]) -> tuple[dict, list, bool, dict]:
    response = requests.get(PUBLIC_TIMELINE_BACKUP, headers=HEADERS, timeout=15)
    response.raise_for_status()
    feed = response.json()
    if feed.get("stale") or feed.get("source_scope") != "timeline":
        raise ValueError("备用时间线没有可用的近期数据")
    activities = {}
    originals = {}
    for item in feed["tweets"] + feed["radar_context"]:
        status_id = item.get("id", "")
        url = f"https://x.com/thsottiaux/status/{status_id}"
        if not isinstance(status_id, str) or not status_id.isascii() or not status_id.isdecimal() or item.get("url") != url:
            continue
        key = f"https://twitter.com/thsottiaux/status/{status_id}"
        text = item.get("text") or ""
        if item.get("is_reply") is True or text.startswith("RT @") or key in activities:
            continue
        if item.get("is_reply") is False:
            activity = {
                "key": key, "id": status_id, "kind": "发帖", "author_id": TIBO_ID,
                "published": int(datetime.fromisoformat(item["at"]).timestamp()),
            }
        elif int(status_id) > start_id and key not in known:
            # 普通动态的摘要没有回复标记，必须核对原帖元数据。
            try:
                activity = activity_from_post(read_status(status_id))
            except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
                print(f"[WARN] 未能确认帖子 {status_id} 是否为主帖：{type(exc).__name__}")
                continue
        else:
            continue
        if activity is None or activity["id"] != status_id:
            continue
        activities[key] = {**activity, "source": "codex-reset.com"}
        originals[key] = text
    print("[WARN] 使用 Codex Reset 备用数据，覆盖有限，保留主时间线检查位置。")
    return activities, [], False, originals


def activity_from_post(post: dict) -> dict | None:
    author = post.get("author") or {}
    status_id = post.get("id", "")
    if not isinstance(status_id, str) or not status_id.isascii() or not status_id.isdecimal():
        return None
    if author.get("id") != TIBO_ID or post.get("reposted_by") or post.get("replying_to") or post.get("replying_to_status"):
        return None
    return {
        "key": f"https://twitter.com/thsottiaux/status/{status_id}",
        "id": status_id, "kind": "引用" if post.get("quote") else "发帖", "author_id": TIBO_ID,
        "published": post["created_timestamp"],
    }


def read_timeline(previous_head: set[str], start_id: int, known: set[str]) -> tuple[dict, list, bool, dict]:
    activities = {}
    originals = {}
    cursors = set()
    cursor = None
    head = []
    for index in range(MAX_PAGES):
        try:
            page = read_timeline_page(cursor)
        except (requests.RequestException, ValueError):
            if not activities:
                return read_backup_timeline(start_id, known)
            print("[WARN] 时间线翻页失败，保留上一轮检查位置，稍后再补查。")
            return activities, head, False, originals
        current = set()
        for post in page["results"]:
            activity = activity_from_post(post)
            if activity:
                key = activity["key"]
                current.add(key)
                activities.setdefault(key, activity)
                originals.setdefault(key, post.get("text") or "")
        if index == 0:
            head = sorted(current)
        cursor = (page.get("cursor") or {}).get("bottom")
        if not previous_head or current & previous_head or not cursor:
            return activities, head, True, originals
        if cursor in cursors:
            break
        cursors.add(cursor)
    print("[WARN] 时间线尚未翻到上一轮，保留检查位置。")
    return activities, head, False, originals


def read_status(status_id: str, translate: bool = False) -> dict:
    response = requests.get(
        f"{FX_API}/status/{status_id}", params={"lang": "zh-cn"} if translate else {},
        headers=HEADERS, timeout=8,
    )
    response.raise_for_status()
    return response.json()["status"]


def fetch_post_body(activity: dict, fallback: str) -> tuple[str, str, bool]:
    status_id = activity["id"]
    try:
        post = read_status(status_id, translate=True)
        if post["id"] != status_id or post["author"]["id"] != TIBO_ID:
            raise ValueError("帖子 ID 或作者不匹配")
    except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
        print(f"[WARN] 帖子 {status_id} 的中文译文暂不可用：{type(exc).__name__}")
        return "帖子原文", fallback or "暂未取得帖子正文。", contains_reset({"summary": fallback})

    original = post.get("text") or fallback
    mentions_reset = contains_reset({"summary": original})
    translation = (post.get("translation") or {}).get("text")
    if isinstance(translation, str) and translation.strip():
        return "帖子中文译文", translation.strip(), mentions_reset
    label = "帖子正文" if (post.get("lang") or "").startswith("zh") else "帖子原文（暂无中文译文）"
    return label, original or "此帖没有可显示的文字。", mentions_reset


def format_notification(batch: list[dict], originals: dict) -> str:
    sections = []
    for activity in batch:
        status_id = activity["id"]
        kind = activity["kind"]
        label, body, mentions_reset = fetch_post_body(activity, originals.get(activity["key"], ""))
        published = datetime.fromtimestamp(activity["published"], BEIJING).strftime("%Y-%m-%d %H:%M")
        hint = " · 提到 reset" if mentions_reset else ""
        link = f"https://x.com/i/status/{status_id}"
        sections.append(
            f"**{kind}{hint}** · 发布时间 {published}（北京时间）\n\n"
            f"{label}\n\n{escape(body, quote=False)}\n\n[原帖]({link})"
        )
    sources = "[FxEmbed](https://fxembed.com/)"
    if any(activity.get("source") == "codex-reset.com" for activity in batch):
        sources += "、[Codex Reset](https://codex-reset.com/)"
    return "\n\n---\n\n".join(sections) + f"\n\n数据和译文来源：{sources}"


def main() -> None:
    load_dotenv()
    serverchan_key = os.getenv("SERVERCHAN_KEY", "")
    feishu_webhook = os.getenv("FEISHU_WEBHOOK_URL", "")
    if not serverchan_key and not feishu_webhook:
        raise RuntimeError("至少配置 SERVERCHAN_KEY 或 FEISHU_WEBHOOK_URL")

    old = SENT_FILE.read_text(encoding="utf-8") if SENT_FILE.exists() else "{}"
    state = json.loads(old)
    seen = set(state.get("sent_ids", []))
    timeline = state.get("timeline")
    start_id = int(timeline["start_id"]) if timeline else 0
    activities, head, complete, originals = read_timeline(
        set(timeline["head"]) if timeline else set(), start_id, seen,
    )
    print(f"读取到 Tibo 的公开主帖和引用帖 {len(activities)} 条")
    if timeline is None:
        if not activities:
            raise RuntimeError("时间线中没有可建立起点的 Tibo 帖子")
        start_id = max(int(item["id"]) for item in activities.values())
        timeline = {"head": head, "start_id": str(start_id), "pending": []}
        seen.update(activities)
        print("已记录当前时间线为起点，已有历史动态不会补发。")

    pending = [activity for activity in timeline["pending"] if activity["kind"] in POST_KINDS]
    timeline["pending"] = pending
    queued = {activity["key"] for activity in pending}
    new = [
        activity for activity in activities.values()
        if activity["key"] not in seen and activity["key"] not in queued
        and int(activity["id"]) > start_id
    ]
    pending.extend(sorted(new, key=lambda activity: activity["published"]))
    print(f"新发现 {len(new)} 条，待发 {len(pending)} 条")
    if complete and head:
        timeline["head"] = head
    if pending:
        batch = pending[:POSTS_PER_NOTIFICATION]
        content = format_notification(batch, originals)
        title = f"Tibo 的 X 动态（{len(batch)} 条）"
        delivered = False
        if serverchan_key:
            delivered = wechat_push(serverchan_key, title, content)
            print(f"微信推送 {len(batch)} 条：{'OK' if delivered else 'FAIL'}")
        if feishu_webhook:
            feishu_delivered = feishu_push(feishu_webhook, title, content)
            delivered = delivered or feishu_delivered
        if delivered:
            seen.update(activity["key"] for activity in batch)
            del pending[:len(batch)]
        else:
            print("[WARN] 推送失败，待发动态保留给下一轮。")

    state["sent_ids"] = sorted(seen)
    state["timeline"] = timeline
    updated = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    if updated != old:
        SENT_FILE.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    main()
