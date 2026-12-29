"""从公开数据源读取 Tibo 的 Codex 重置公告，推送飞书和微信。"""

import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).parent))

from deduper import filter_new, load_sent, save_sent
from feishu_pusher import push as feishu_push
from wechat_pusher import push as wechat_push


SENT_FILE = Path(__file__).parent / "sent_tweets.json"


RESET_FEED_URL = "https://tokenusage.dev/api/resets"
RESET_FEED_SOURCE = "https://tokenusage.dev/resets"
RESET_FEED_BASELINE = "tokenusage.dev:reset-feed-initialized"
RESET_TYPES = {
    "automatic": "自动重置",
    "banked": "可手动使用的重置次数",
    "both": "自动重置与可手动使用的重置次数",
}


def fetch_reset_announcements() -> list[dict]:
    response = requests.get(RESET_FEED_URL, timeout=20)
    response.raise_for_status()
    feed = response.json()
    if not isinstance(feed.get("resets"), list):
        raise RuntimeError("公开数据源未返回 Codex 重置公告列表")

    print(f"  数据源最近成功检查 X 的时间：{feed.get('lastPolledAt') or '未知'}")
    announcements = []
    seen = set()
    for item in feed["resets"]:
        status_id = item["postId"]
        if not isinstance(status_id, str) or not status_id.isascii() or not status_id.isdecimal():
            raise ValueError("公开数据源返回了无效的 X 帖子 ID")
        if status_id in seen:
            continue
        seen.add(status_id)
        published = datetime.fromisoformat(item["postedAt"])
        reset_type = RESET_TYPES.get(item.get("resetType"), "类型未标注")
        announcements.append({
            "id": f"https://twitter.com/thsottiaux/status/{status_id}",
            "status_id": status_id,
            "summary": f"Tibo 发布了 Codex reset 相关公告（{reset_type}）。",
            "link": f"https://x.com/thsottiaux/status/{status_id}",
            "published": format_datetime(published),
            "posted_at": published,
        })
    return sorted(announcements, key=lambda tweet: tweet["posted_at"], reverse=True)


def fetch_post_body(status_id: str) -> tuple[str, str]:
    """按原帖 ID 获取简体中文译文，服务不可用时保留重置提醒。"""
    try:
        response = requests.get(
            f"https://api.fxtwitter.com/2/status/{status_id}",
            params={"lang": "zh-cn"},
            headers={"User-Agent": "codex_reset_reminder/1.0 (+https://github.com/858767375/codex_reset_reminder)"},
            timeout=8,
        )
        response.raise_for_status()
        post = response.json()["status"]
        if post["id"] != status_id or post["author"]["id"] != "1953337039510003712":
            raise ValueError("帖子 ID 或作者不匹配")
    except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
        print(f"  [WARN] 帖子 {status_id} 正文暂不可用：{type(exc).__name__}")
        return "帖子正文", "暂未取得帖子正文。"

    translation = (post.get("translation") or {}).get("text")
    if isinstance(translation, str) and translation.strip():
        return "帖子中文译文（FxEmbed）", translation.strip()
    original = post.get("text")
    if isinstance(original, str) and original.strip():
        label = "帖子正文" if post.get("lang", "") in ("zh", "zh-cn", "zh-tw") else "帖子原文（暂无中文译文）"
        return label, original.strip()
    return "帖子正文", "暂未取得帖子正文。"


def contains_reset(tweet: dict) -> bool:
    return "reset" in tweet.get("summary", "").lower()


def format_time(pub_date: str) -> str:
    if not pub_date:
        return "未知时间"
    try:
        cst = parsedate_to_datetime(pub_date).astimezone(
            timezone(timedelta(hours=8))
        )
        return cst.strftime("%Y-%m-%d %H:%M") + " (北京时间)"
    except Exception:
        return pub_date


def main() -> None:
    load_dotenv()

    feishu_webhook = os.getenv("FEISHU_WEBHOOK_URL", "")
    serverchan_key = os.getenv("SERVERCHAN_KEY", "")

    if not feishu_webhook and not serverchan_key:
        raise RuntimeError("至少配置 FEISHU_WEBHOOK_URL 或 SERVERCHAN_KEY")

    print("[1/4] 读取 Tibo 的 Codex 重置公告（tokenusage.dev）...")
    tweets = fetch_reset_announcements()
    print(f"  拉到 {len(tweets)} 条")
    print("  帖子 IDs: " + ", ".join(tweet["status_id"] for tweet in tweets))

    sent_ids = load_sent(str(SENT_FILE))
    if RESET_FEED_BASELINE not in sent_ids and tweets:
        # 首次启动保留最近 24 小时内的一条公告，避免批量推送历史记录。
        latest = tweets[0]
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        history = tweets[1:] if latest["posted_at"] >= cutoff else tweets
        sent_ids.update(tweet["id"] for tweet in history)
        sent_ids.add(RESET_FEED_BASELINE)
        print(f"  首次读取，跳过 {len(history)} 条历史公告")
    new_tweets = filter_new(tweets, sent_ids)
    print(f"[2/4] 去重后新帖子 {len(new_tweets)} 条")

    pushed = 0
    print("[3/4] 检查 reset 并推送...")
    for tweet in new_tweets:
        should_push = contains_reset(tweet)
        delivered = False

        if should_push:
            title = "Tibo Codex Reset 信号"
            body_label, post_body = fetch_post_body(tweet["status_id"])
            content = (
                f"发布时间：{format_time(tweet.get('published', ''))}\n\n"
                f"{body_label}\n\n{post_body}\n\n"
                f"{tweet['summary']}\n\n数据来源：{RESET_FEED_SOURCE}"
            )
            if feishu_webhook:
                ok = feishu_push(feishu_webhook, title, content, tweet["link"])
                delivered = delivered or ok
                print(f"  飞书推送 {tweet['status_id']}: {'OK' if ok else 'FAIL'}")
            if serverchan_key:
                ok = wechat_push(serverchan_key, title, content, tweet["link"])
                delivered = delivered or ok
                print(f"  微信推送 {tweet['status_id']}: {'OK' if ok else 'FAIL'}")
            if delivered:
                pushed += 1
            else:
                print(f"  [WARN] {tweet['status_id']} 推送失败，下次继续重试")
        else:
            print(f"  跳过 {tweet['status_id']}: 未命中 reset")

        if not should_push or delivered:
            sent_ids.add(tweet["id"])

    print("[4/4] 保存去重记录...")
    save_sent(str(SENT_FILE), sent_ids)
    print(f"[完成] 推送 {pushed} 条，共处理 {len(new_tweets)} 条新帖子")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("[ERROR] 运行失败，完整 traceback 如下：", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
