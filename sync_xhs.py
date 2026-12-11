#!/usr/bin/env python3
"""
小红书 (XHS / RedNote) Sync
---------------------------
和 sync_content.py(IG)分开的一支程序:抓 competitors 表里 tracker = 'XHS' 的账号,
写进同一张 posts 表。之后的 转录 → AI 拆解 → 我的稿 → 出网页 全部照旧。

- 一个账号跑一次 Apify,每次最多 20 篇(Apify 免费帐号一次的上限)。
- 先跑第一个账号;第一个就失败的话马上停,不会继续花钱跑后面的。
- 每次跑都设了花费上限(XHS_MAX_USD,预设 $0.30)。
- 收录规则和 IG 一样:ER、留言数、超过自己平常几倍,过任何一个就收;
  每个账号至少收 TOP_N_PER_COMP 篇、最多 MAX_PER_COMP 篇。

competitors 表:username = 小红书用户 ID(24 位),也可以直接贴主页链接;tracker = 'XHS'。
第一次抓到以后,会把昵称写进 notes(「小红书 · 昵称」),网页上显示的就是它。

Env (required): APIFY_TOKEN, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
Env (optional): XHS_NOTES (20)  XHS_DAYS_BACK (180)  XHS_MAX_USD (0.30)
                + sync_content.py 的 MIN_ER / MIN_COMMENTS / OUTLIER_X ...
"""

import os
import re
import statistics
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone

import sync_content as ig  # 共用 HTTP / Supabase 工具和阈值

TRACKER = "XHS"
ACTOR = "memo23~xiaohongshu-all-in-one-scraper"
API = "https://api.apify.com/v2"
NOTES = min(max(ig._envi("XHS_NOTES", 20), 5), 100)
DAYS_BACK = ig._envi("XHS_DAYS_BACK", 180)  # 小红书发得没 IG 密,看半年
MAX_USD = ig._envf("XHS_MAX_USD", 0.30)
POLL_INTERVAL = 15
NOTE_PREFIX = "小红书 · "


def user_id(text):
    """'5fa4…' 或 '…/user/profile/5fa4…?xsec_token=…' → 24 位 ID;认不出来就回 ''。"""
    m = re.search(r"(?:/user/profile/)?\b([0-9a-f]{24})\b", (text or "").strip().lower())
    return m.group(1) if m else ""


def fetch_accounts():
    rows = ig.sb(f"competitors?select=id,username,notes&tracker=eq.{TRACKER}"
                 "&active=is.true&order=id")
    out, seen = [], set()
    for r in rows:
        uid = user_id(r.get("username"))
        if not uid:
            print(f"  WARNING: 这个不是小红书 ID 或主页链接,跳过: {str(r.get('username'))[:60]}")
            continue
        if uid not in seen:
            seen.add(uid)
            out.append({"row_id": r["id"], "uid": uid, "notes": r.get("notes") or ""})
    return out


# ---------------------------------------------------------------------------
# Apify
# ---------------------------------------------------------------------------


def scrape(token, uid):
    auth = {"Authorization": f"Bearer {token}"}
    run = ig._request(
        f"{API}/acts/{ACTOR}/runs?maxTotalChargeUsd={MAX_USD}", "POST",
        {"creators": [f"https://www.xiaohongshu.com/user/profile/{uid}"],
         "includeCreatorNotes": True, "maxNotesPerCreator": NOTES, "maxItems": NOTES},
        dict(auth), timeout=120)["data"]
    run_id = run["id"]
    print(f"  run {run_id}")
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


# ---------------------------------------------------------------------------
# Transform
# ---------------------------------------------------------------------------


def num(v):
    """889 / '889' / '1.2万' / None → int"""
    if isinstance(v, (int, float)):
        return int(v)
    m = re.match(r"\s*([\d.,]+)\s*(万|w|k|千)?", str(v or ""), re.I)
    if not m:
        return 0
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return 0
    return int(n * {"万": 10000, "w": 10000, "k": 1000, "千": 1000}.get((m.group(2) or "").lower(), 1))


def https(url):
    """只收 http(s) 链接,统一成 https(网页是 https,混 http 图片会被浏览器挡)。"""
    url = url if isinstance(url, str) else ""
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url if url.startswith("https://") else None


def cover(note):
    imgs = note.get("images") or []
    first = imgs[0] if isinstance(imgs, list) and imgs else None
    if isinstance(first, dict):
        first = first.get("url")
    return https(note.get("coverUrl")) or https(first)


def to_rec(note, uid, followers, today):
    nid = user_id(note.get("noteId"))  # 同样是 24 位
    if not nid:
        return None
    title = (note.get("title") or "").strip()
    text = re.sub(r"\[话题\]#", "", note.get("text") or "").strip()
    caption = text if (not title or text.startswith(title)) else f"{title}\n{text}".strip()
    video = https(note.get("videoUrl"))
    is_video = note.get("kind") == "video" or bool(video)
    tags = [t for t in (note.get("hashtags") or []) if isinstance(t, str)]
    likes, comments = num(note.get("likes")), num(note.get("comments"))
    return {
        "row": {
            "post_id": nid,
            "tracker": TRACKER,
            "competitor": uid,
            "caption": caption[:5000],
            "post_type": "Video" if is_video else
                         ("Carousel" if num(note.get("imageCount")) > 1 else "Image"),
            "likes": likes,
            "comments": comments,
            "followers": followers,
            "post_date": ig.parse_date(note.get("publishedAt")),
            "post_url": f"https://www.rednote.com/explore/{nid}",
            "thumbnail_url": cover(note),
            "video_url": video,
            "hashtags": ", ".join(tags),
            "is_video": is_video,
            "last_synced": today,
        },
        "eng": likes + comments,
        "er": (likes + comments) / followers,
        "comments": comments,
        "score": (likes + comments * 3) / followers * 100,
    }


def pick(recs):
    """和 IG 同一套规则:三项过一项就收,至少 TOP_N 篇,最多 MAX_PER_COMP 篇。"""
    cutoff = (date.today() - timedelta(days=DAYS_BACK)).isoformat()
    med = statistics.median(r["eng"] for r in recs) if len(recs) >= 3 else 0
    best = sorted(recs, key=lambda r: -r["score"])
    kept = [r for r in best
            if (r["row"]["post_date"] or cutoff) >= cutoff and r["eng"] >= ig.MIN_ENGAGE
            and (r["er"] >= ig.MIN_ER or r["comments"] >= ig.MIN_COMMENTS
                 or (med > 0 and r["eng"] >= ig.OUTLIER_X * med))]
    for r in best:  # 补位
        if len(kept) >= ig.TOP_N_PER_COMP:
            break
        if r not in kept:
            kept.append(r)
    return kept[:ig.MAX_PER_COMP]


def to_rows(items, uid, today):
    """→ (昵称, 粉丝数, 抓到几篇, 要入库的 rows)"""
    prof = next((i for i in items if i.get("type") == "creator"), {})
    notes = [i for i in items if i.get("type") == "note"]
    name = (prof.get("name") or next((n.get("authorName") for n in notes if n.get("authorName")), "")
            or "").strip()
    followers = num(prof.get("followers"))
    if not followers:
        return name, 0, len(notes), []
    recs = {}
    for n in notes:
        r = to_rec(n, uid, followers, today)
        if r:
            recs[r["row"]["post_id"]] = r
    return name, followers, len(notes), [r["row"] for r in pick(list(recs.values()))]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def save(acc, name, rows):
    ig.sb("posts?on_conflict=post_id", method="POST", data=rows,
          prefer="resolution=merge-duplicates,return=minimal")
    if name and (not acc["notes"] or acc["notes"].startswith("小红书")):
        ig.sb(f"competitors?id=eq.{acc['row_id']}", method="PATCH",
              data={"notes": NOTE_PREFIX + name[:60]}, prefer="return=minimal")


def main():
    token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if not token or not ig.SUPABASE_URL or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("ERROR: APIFY_TOKEN / SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY required")
        sys.exit(1)
    accounts = fetch_accounts()
    if not accounts:
        print("competitors 表里没有 tracker = XHS 而且 active 打勾的账号 — 不用抓小红书。")
        return
    print(f"[小红书] {len(accounts)} 个账号,每个最多 {NOTES} 篇")

    today = datetime.now(timezone.utc).date().isoformat()
    total, bad = 0, []
    for i, acc in enumerate(accounts):
        print(f"[{i + 1}/{len(accounts)}] {acc['uid']}")
        try:
            name, followers, got, rows = to_rows(scrape(token, acc["uid"]), acc["uid"], today)
            if not rows:
                raise RuntimeError(f"没有可用的资料(昵称 {name or '?'},粉丝 {followers},笔记 {got} 篇)")
            save(acc, name, rows)
            total += len(rows)
            print(f"  ✓ {name} · {followers:,} 粉 · 抓到 {got} 篇 · 入库 {len(rows)} 篇")
        except Exception as exc:
            bad.append(acc["uid"])
            print(f"::warning title=小红书::{acc['uid']} 抓不到: {exc}")
            if i == 0:
                print("第一个账号就失败,先停下来,不再花钱跑后面的账号。")
                break

    if total:
        # 视频链接几天就过期;这次刷新了,之前转录失败的再给一次机会
        mark = urllib.parse.quote("(转录失败)")
        ig.sb(f"posts?tracker=eq.{TRACKER}&transcript=eq.{mark}&last_synced=eq.{today}",
              method="PATCH", data={"transcript": None}, prefer="return=minimal")
    print(f"Done: {total} 篇小红书入库" + (f",{len(bad)} 个账号失败" if bad else ""))
    if not total:
        sys.exit(1)


if __name__ == "__main__":
    main()
