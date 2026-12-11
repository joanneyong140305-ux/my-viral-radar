#!/usr/bin/env python3
"""
Facebook Sync
-------------
抓 competitors 表里 tracker = 'FB' 的公开专页(Page),写进同一张 posts 表。
之后的 转录 → AI 拆解 → 我的稿 → 出网页 全部照旧。收录规则和 IG / 小红书一样。

- 用 Apify 官方的两支程序:pages(粉丝数)+ posts(帖子)。
- 每个专页最多 20 篇,每次跑都设了花费上限。第一个专页就失败的话马上停。

competitors 表:username = 专页名字(facebook.com/ 后面那一段),也可以贴主页链接;tracker = 'FB'。
分享链接(facebook.com/share/…)不行,要打开后的主页网址。个人账号也不行,只能公开专页。
第一次抓到以后,会把专页名称写进 notes(「Facebook · 名称」),网页上显示的就是它。

Env (required): APIFY_TOKEN, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
Env (optional): FB_POSTS (20)  FB_MAX_USD (0.15,一个专页的上限)
"""

import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone

import sync_content as ig  # 共用 HTTP / Supabase 工具和阈值
import sync_xhs as xhs     # 共用收录规则和小工具

TRACKER = "FB"
PAGES_ACTOR = "apify~facebook-pages-scraper"
POSTS_ACTOR = "apify~facebook-posts-scraper"
API = "https://api.apify.com/v2"
POSTS = min(max(ig._envi("FB_POSTS", 20), 5), 100)
MAX_USD = ig._envf("FB_MAX_USD", 0.15)
POLL_INTERVAL = 15
NOTE_HEAD = "Facebook"


def handle(text):
    """'Apple' / 'https://www.facebook.com/apple/?x=1' → 'apple';认不出来就回 ''。"""
    t = (text or "").strip()
    if "facebook.com" in t:
        u = urllib.parse.urlparse(t if "://" in t else "https://" + t)
        parts = [p for p in u.path.split("/") if p]
        if not parts or parts[0] == "share":
            return ""
        if parts[0] == "profile.php":
            t = (urllib.parse.parse_qs(u.query).get("id") or [""])[0]
        elif parts[0] in ("people", "p") and len(parts) > 1:
            t = parts[-1]
        else:
            t = parts[0]
    t = t.lstrip("@").lower()
    return t if re.fullmatch(r"[\w.\-]+", t) else ""


def fetch_accounts():
    rows = ig.sb(f"competitors?select=id,username,notes&tracker=eq.{TRACKER}"
                 "&active=is.true&order=id")
    out, seen = [], set()
    for r in rows:
        h = handle(r.get("username"))
        if not h:
            print(f"  WARNING: 这个不是 Facebook 专页,跳过: {str(r.get('username'))[:60]}")
            continue
        if h not in seen:
            seen.add(h)
            out.append({"row_id": r["id"], "handle": h, "notes": r.get("notes") or ""})
    return out


# ---------------------------------------------------------------------------
# Apify
# ---------------------------------------------------------------------------


def run_actor(token, actor, payload, max_usd):
    auth = {"Authorization": f"Bearer {token}"}
    run_id = ig._request(f"{API}/acts/{actor}/runs?maxTotalChargeUsd={max_usd}",
                         "POST", payload, dict(auth), timeout=120)["data"]["id"]
    print(f"  {actor.split('~')[1]} run {run_id}")
    deadline = time.time() + ig.POLL_TIMEOUT
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        st = ig._request(f"{API}/actor-runs/{run_id}", headers=dict(auth), timeout=30)["data"]
        if st["status"] == "SUCCEEDED":
            items = ig._request(
                f"{API}/datasets/{st['defaultDatasetId']}/items?clean=true",
                headers=dict(auth), timeout=120)
            return items if isinstance(items, list) else []
        if st["status"] in ("FAILED", "ABORTED", "TIMED-OUT"):
            raise RuntimeError(f"Apify run {st['status']}: {st.get('statusMessage') or ''}")
    try:  # 没人会来拿结果了,停掉免得继续计费
        ig._request(f"{API}/actor-runs/{run_id}/abort", "POST", headers=dict(auth), timeout=30)
    except Exception as exc:
        print(f"  WARNING: could not abort {run_id}: {exc}")
    raise TimeoutError(f"run {run_id} 超过 {ig.POLL_TIMEOUT} 秒还没跑完")


def scrape(token, h):
    url = [{"url": f"https://www.facebook.com/{h}"}]
    pages = run_actor(token, PAGES_ACTOR, {"startUrls": url}, 0.05)
    posts = run_actor(token, POSTS_ACTOR, {"startUrls": url, "resultsLimit": POSTS}, MAX_USD)
    return pages, posts


# ---------------------------------------------------------------------------
# Transform
# ---------------------------------------------------------------------------


def walk(node):
    """把一层层的 JSON 摊平成 (key, 字符串) 一个一个吐出来。"""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, str):
                yield k, v
            else:
                yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


VIDEO_KEYS = ("browser_native_sd_url", "browser_native_hd_url", "playable_url",
              "progressive_url", "videoUrl", "video_url", "sdUrl", "hdUrl")


def find_video(media):
    found = {}
    for k, v in walk(media):
        if k in VIDEO_KEYS and xhs.https(v):
            found.setdefault(k, v)
    return next((xhs.https(found[k]) for k in VIDEO_KEYS if k in found), None)


def find_cover(media):
    urls = [(k, v) for k, v in walk(media)
            if xhs.https(v) and "fbcdn.net" in v and re.search(r"\.(jpe?g|png|webp)", v, re.I)]
    best = next((v for k, v in urls if k == "thumbnail"), None) or (urls[0][1] if urls else None)
    return xhs.https(best)


def to_rec(p, h, followers, today):
    pid = str(p.get("postId") or "").strip()
    if not re.fullmatch(r"[\w\-]+", pid):
        return None
    shared = p.get("sharedPost") if isinstance(p.get("sharedPost"), dict) else {}
    caption = (p.get("text") or shared.get("text") or "").strip()
    media = [m for m in (p.get("media") or []) if isinstance(m, dict)]
    url = xhs.https(p.get("url")) or xhs.https(p.get("topLevelUrl")) or f"https://www.facebook.com/{pid}"
    video = find_video(media)
    is_video = (bool(p.get("isVideo")) or bool(video) or "/reel/" in url or "/videos/" in url
                or any(m.get("__typename") == "Video" for m in media))
    likes, comments = xhs.num(p.get("likes")), xhs.num(p.get("comments"))
    return {
        "row": {
            "post_id": f"fb_{pid}",
            "tracker": TRACKER,
            "competitor": h,
            "caption": caption[:5000],
            "post_type": "Video" if is_video else
                         ("Carousel" if len(media) > 1 else ("Image" if media else "Text")),
            "likes": likes,
            "comments": comments,
            "followers": followers,
            "post_date": ig.parse_date(p.get("time")) or ig.parse_date(p.get("timestamp")),
            "post_url": url,
            "thumbnail_url": find_cover(media),
            "video_url": video,
            "hashtags": ", ".join(dict.fromkeys(re.findall(r"#(\w{2,})", caption))),
            "is_video": is_video,
            "last_synced": today,
        },
        "eng": likes + comments,
        "er": (likes + comments) / followers,
        "comments": comments,
        "score": (likes + comments * 3) / followers * 100,
    }


def to_rows(pages, posts, h, today):
    """→ (专页名称, 粉丝数, 抓到几篇, 要入库的 rows)"""
    page = next((p for p in pages if not p.get("error")
                 and (p.get("followers") or p.get("likes"))), {})
    name = str(page.get("title") or "").split(" | ")[0].strip()  # 「名称 | 城市」只要名称
    followers = xhs.num(page.get("followers")) or xhs.num(page.get("likes"))
    good = [p for p in posts if not p.get("error") and p.get("postId")]
    if not followers:
        return name, 0, len(good), []
    recs = {}
    for p in good:
        r = to_rec(p, h, followers, today)
        if r:
            recs[r["row"]["post_id"]] = r
    return name, followers, len(good), [r["row"] for r in xhs.pick(list(recs.values()))]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def save(acc, name, rows):
    ig.sb("posts?on_conflict=post_id", method="POST", data=rows,
          prefer="resolution=merge-duplicates,return=minimal")
    if name and (not acc["notes"] or acc["notes"].startswith(NOTE_HEAD)):
        ig.sb(f"competitors?id=eq.{acc['row_id']}", method="PATCH",
              data={"notes": f"{NOTE_HEAD} · {name[:60]}"}, prefer="return=minimal")


def main():
    token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if not token or not ig.SUPABASE_URL or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("ERROR: APIFY_TOKEN / SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY required")
        sys.exit(1)
    accounts = fetch_accounts()
    if not accounts:
        print("competitors 表里没有 tracker = FB 而且 active 打勾的账号 — 不用抓 Facebook。")
        return
    print(f"[Facebook] {len(accounts)} 个专页,每个最多 {POSTS} 篇")

    today = datetime.now(timezone.utc).date().isoformat()
    total, bad = 0, []
    for i, acc in enumerate(accounts):
        print(f"[{i + 1}/{len(accounts)}] {acc['handle']}")
        try:
            pages, posts = scrape(token, acc["handle"])
            name, followers, got, rows = to_rows(pages, posts, acc["handle"], today)
            if not rows:
                raise RuntimeError(f"没有可用的资料(专页 {name or '?'},粉丝 {followers},帖子 {got} 篇)")
            save(acc, name, rows)
            total += len(rows)
            vids = sum(1 for r in rows if r["is_video"])
            print(f"  ✓ {name} · {followers:,} 粉 · 抓到 {got} 篇 · 入库 {len(rows)} 篇"
                  f"(视频 {vids},有视频档 {sum(1 for r in rows if r['video_url'])},"
                  f"有封面 {sum(1 for r in rows if r['thumbnail_url'])})")
        except Exception as exc:
            bad.append(acc["handle"])
            print(f"::warning title=Facebook::{acc['handle']} 抓不到: {exc}")
            if i == 0:
                print("第一个专页就失败,先停下来,不再花钱跑后面的。")
                break

    if total:
        # 视频链接几天就过期;这次刷新了,之前转录失败的再给一次机会
        mark = urllib.parse.quote("(转录失败)")
        ig.sb(f"posts?tracker=eq.{TRACKER}&transcript=eq.{mark}&last_synced=eq.{today}",
              method="PATCH", data={"transcript": None}, prefer="return=minimal")
    print(f"Done: {total} 篇 Facebook 入库" + (f",{len(bad)} 个专页失败" if bad else ""))
    if not total:
        sys.exit(1)


if __name__ == "__main__":
    main()
