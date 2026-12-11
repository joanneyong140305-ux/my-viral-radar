#!/usr/bin/env python3
"""
Viral Posts Dashboard Generator
--------------------------------
Pulls the posts table from Supabase and bakes a static dashboard into
docs/index.html for GitHub Pages.

- Videos play inline via Instagram's official /embed/ iframe (never expires).
- Status writes go straight to Supabase from the browser using the anon key
  (baked into the page). RLS + a column-level grant limit anon to updating
  the status column only, so the key is safe to publish — no login needed.

Env: SUPABASE_URL, SUPABASE_ANON_KEY, SUPABASE_SERVICE_ROLE_KEY.
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")  # public key, baked into the page
# Set on GitHub → Settings → Secrets and variables → Actions → Variables.
# Falls back to sensible defaults so the page still builds before they're set.
BRAND = os.environ.get("BRAND") or "爆款雷达"
SYNC_DAY = os.environ.get("SYNC_DAY") or "每周"
TRACKER_LABEL = {"IG": BRAND + " 竞对", "XHS": "小红书", "FB": "Facebook"}
PLAT = {"XHS": "xhs", "FB": "fb"}  # 其余都算 IG
STATUSES = ["未处理", "拍摄中", "已处理", "跳过"]

# comment-bait CTA patterns — require an explicit gated keyword:
# 留言「X」 / comment "X" / comment WORD below / comment the word X / drop a comment / type "X"
BAIT_RE = re.compile(
    r"留言"
    r"|(?i:comment)\s*[\"'“”‘’『「【]"        # comment "X"
    r"|(?i:comment)\s+[A-Z0-9]{2,}\b"          # comment WORD (all-caps keyword)
    r"|(?i:comment\s+the\s+word)\b"            # comment the word X
    r"|(?i:comment\s+\S{1,20}\s+below)\b"      # comment X below
    r"|(?i:drop\s+a\s+comment)"
    r"|(?i:type)\s*[\"'“”‘’]?\S{1,20}[\"'“”‘’]?(?i:\s+below)\b",
)

OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "index.html")


def fetch_posts(key):
    """Fetch all rows from the Supabase posts table (paginated)."""
    rows, offset, page = [], 0, 1000
    while True:
        url = f"{SUPABASE_URL}/rest/v1/posts?select=*&order=viral_score.desc.nullslast"
        req = urllib.request.Request(url, headers={
            "apikey": key,
            "Range-Unit": "items", "Range": f"{offset}-{offset+page-1}",
        })
        with urllib.request.urlopen(req, timeout=60) as resp:
            batch = json.loads(resp.read())
        rows.extend(batch)
        if len(batch) < page:
            break
        offset += page
    return rows


def _handle(name):
    """Normalise a competitor handle the way sync_content.py does, so the two
    scripts always agree on what '@Nike' and 'instagram.com/nike/' mean."""
    n = (name or "").strip()
    xhs = re.search(r"/user/profile/([0-9a-f]{24})", n.lower())  # 小红书主页链接
    if xhs:
        return xhs.group(1)
    if "facebook.com" in n:  # Facebook 专页链接(和 sync_fb.handle 一致)
        u = urllib.parse.urlparse(n if "://" in n else "https://" + n)
        parts = [p for p in u.path.split("/") if p]
        if not parts or parts[0] == "share":
            return ""
        if parts[0] == "profile.php":
            return (urllib.parse.parse_qs(u.query).get("id") or [""])[0]
        n = parts[-1] if parts[0] in ("people", "p") and len(parts) > 1 else parts[0]
    if "instagram.com" in n:
        parts = [p for p in urllib.parse.urlparse(n).path.split("/") if p]
        if not parts or parts[0] in ("p", "reel", "reels", "stories", "tv"):
            return ""
        n = parts[0]
    return n.lstrip("@").strip().lower()


def fetch_active_handles(key):
    """Handles ticked `active` in the competitors table.

    Returns None when the table cannot be read or is empty. The caller then
    skips filtering, so a key problem or an older schema still builds the full
    dashboard instead of an empty one.
    """
    url = f"{SUPABASE_URL}/rest/v1/competitors?select=username,active"
    req = urllib.request.Request(url, headers={"apikey": key})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            rows = json.loads(resp.read())
    except Exception as exc:
        print(f"  WARNING: cannot read the competitors table ({exc}) - "
              "showing every account that has posts")
        return None
    if not rows:
        print("  WARNING: the competitors table is empty - "
              "showing every account that has posts")
        return None
    return {h for h in (_handle(r.get("username"))
                        for r in rows if r.get("active")) if h}


def fetch_names(key):
    """小红书 / Facebook 的显示名称,由 sync 写在 notes「小红书 · 昵称」「Facebook · 名称」。"""
    url = f"{SUPABASE_URL}/rest/v1/competitors?select=username,tracker,notes&tracker=in.(XHS,FB)"
    req = urllib.request.Request(url, headers={"apikey": key})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            rows = json.loads(resp.read())
    except Exception as exc:
        print(f"  WARNING: cannot read the account names ({exc})")
        return {}
    names = {}
    for r in rows:
        head, _, nick = (r.get("notes") or "").partition("·")
        if head.strip() in ("小红书", "Facebook") and nick.strip():
            names[(PLAT.get(r.get("tracker")), _handle(r.get("username")))] = nick.strip()
    return names


def normalize(r):
    post_id = str(r.get("post_id") or "").strip()
    if not post_id:
        return None
    caption = (r.get("caption") or "")[:1000]
    tr = (r.get("transcript") or "")
    brk = (r.get("ai_breakdown") or "")
    er = r.get("engagement_rate") or 0
    plat = PLAT.get(r.get("tracker"), "ig")
    comp = r.get("competitor") or ""
    return {
        "id": post_id,
        "plat": plat,
        "thumb": (r.get("thumbnail_url") or "") if plat != "ig" else "",  # IG 用 embed,不需要
        "purl": {"xhs": "https://www.rednote.com/user/profile/",
                 "fb": "https://www.facebook.com/"}.get(plat, "https://www.instagram.com/")
                + comp + ("/" if plat == "ig" else ""),
        "tracker": TRACKER_LABEL.get(r.get("tracker"), r.get("tracker") or "AI Competitors"),
        "competitor": comp,
        "caption": caption,
        "transcript": tr if tr not in ("(转录失败)", "(视频不可用)", "(无口播内容)") else "",
        "brk": "" if brk.strip() == "(拆解失败)" else brk[:600],
        "my": "" if (r.get("my_script") or "").strip() == "(改写失败)" else (r.get("my_script") or "")[:4000],
        "tags": r.get("hashtags") or "",
        "bait": bool(BAIT_RE.search(caption)),
        "type": r.get("post_type") or "",
        "likes": r.get("likes") or 0,
        "comments": r.get("comments") or 0,
        "er": round(float(er) * 100, 2),
        "followers": r.get("followers") or 0,
        "date": r.get("post_date") or "",
        "url": r.get("post_url") or f"https://www.instagram.com/p/{post_id}/",
        "video": bool(r.get("is_video")) or (r.get("post_type") in ("Video", "Reel")) or bool(r.get("video_url")),
        "ratio": 0,
        "score": float(r.get("viral_score") or 0),
        "status": r.get("status") or "未处理",
    }


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<script>
/* 主题:light(默认)/ dark / system,存在 localStorage 'vr-theme',整个网站共用 */
(function () {
  var KEY = 'vr-theme', root = document.documentElement, pref = 'light';
  try { pref = localStorage.getItem(KEY) || 'light'; } catch (e) {}
  var mq = window.matchMedia ? matchMedia('(prefers-color-scheme: dark)') : null;
  function apply() {
    var dark = pref === 'dark' || (pref === 'system' && mq && mq.matches);
    root.setAttribute('data-theme', dark ? 'dark' : 'light');
    root.setAttribute('data-theme-pref', pref);
  }
  function changed() { apply(); document.dispatchEvent(new Event('themechange')); }
  apply();
  window.vrTheme = {
    get: function () { return pref; },
    set: function (v) { pref = v; try { localStorage.setItem(KEY, v); } catch (e) {} changed(); }
  };
  if (mq && mq.addEventListener) mq.addEventListener('change', function () { if (pref === 'system') changed(); });
  window.addEventListener('storage', function (e) { if (e.key === KEY) { pref = e.newValue || 'light'; changed(); } });
})();
</script>
<title>__BRAND__</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
__FONTS__
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html { scrollbar-color: var(--scroll) var(--bg); }
  body { background: var(--bg); color: var(--text); font-family: var(--font);
    -webkit-font-smoothing: antialiased; }
  ::selection { background: rgba(131,68,209,.3); }
  ::-webkit-scrollbar { width: 10px; height: 10px; }
  ::-webkit-scrollbar-track { background: var(--bg); }
  ::-webkit-scrollbar-thumb { background: var(--scroll); border-radius: 8px; }
  ::-webkit-scrollbar-thumb:hover { background: var(--scroll-hi); }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 6px; }

  .ic { width: 14px; height: 14px; stroke: currentColor; stroke-width: 2;
    stroke-linecap: round; stroke-linejoin: round; fill: none; flex: none; }

  header { position: sticky; top: 0; z-index: 50; background: var(--header-bg);
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--border); padding: 13px 20px 12px; }
  .hrow { display: flex; flex-wrap: wrap; gap: 9px; align-items: center; max-width: 1440px; margin: 0 auto; }
  .brand { display: flex; align-items: center; gap: 10px; margin-right: auto; }
  .mark { width: 31px; height: 31px; border-radius: 9px; display: grid; place-items: center;
    background: linear-gradient(135deg, var(--fire1), var(--fire2));
    box-shadow: 0 4px 16px rgba(131,68,209,.35); }
  .mark .ic { width: 17px; height: 17px; color: #fff; }
  h1 { font-family: var(--disp); font-size: 16.5px; font-weight: 700; letter-spacing: .2px; white-space: nowrap; line-height: 1.15; }
  h1 small { display: block; color: var(--faint); font-family: var(--font); font-weight: 400;
    font-size: 10.5px; letter-spacing: 0; }

  .search { position: relative; }
  .search > .ic { position: absolute; left: 11px; top: 50%; transform: translateY(-50%);
    color: var(--faint); width: 13.5px; pointer-events: none; }
  input#fSearch { background: var(--card); color: var(--text); border: 1px solid var(--border);
    border-radius: 10px; padding: 8px 12px 8px 32px; font-size: 13px; font-family: var(--font);
    width: 200px; transition: border-color .18s, background .18s; }
  input#fSearch:hover { border-color: var(--border-hi); }
  input#fSearch:focus { border-color: var(--accent); outline: none; }
  input#fSearch::placeholder { color: var(--faint); }

  select, .btn { background: var(--card); color: var(--text); border: 1px solid var(--border);
    border-radius: 10px; padding: 8px 11px; font-size: 13px; font-family: var(--font);
    cursor: pointer; transition: border-color .18s, background .18s, color .18s;
    display: inline-flex; align-items: center; gap: 6px; }
  select:hover, .btn:hover { border-color: var(--border-hi); background: var(--card-hi); }
  .btn:active { transform: scale(.97); }
  .btn.on { border-color: var(--accent); color: var(--accent); background: rgba(131,68,209,.08); }

  .plats { display: flex; gap: 4px; max-width: 1440px; margin: 10px auto 0; border-bottom: 1px solid var(--border); }
  .plat { appearance: none; background: none; border: 0; border-bottom: 3px solid transparent; margin-bottom: -1px;
    padding: 9px 16px; font: 600 15px var(--font); color: var(--muted); cursor: pointer;
    display: inline-flex; align-items: center; gap: 8px; transition: color .18s, border-color .18s; }
  .plat:hover { color: var(--text); }
  .plat .cnt { font-family: var(--disp); font-weight: 600; font-size: 11.5px; padding: 1px 8px;
    border-radius: 999px; background: var(--cnt-bg); }
  .plat[aria-selected="true"] { color: var(--text); border-bottom-color: var(--pc); }
  .plat[aria-selected="true"] .cnt { background: var(--pc); color: #fff; }
  .plat[data-p="ig"] { --pc: #c13584; }
  .plat[data-p="xhs"] { --pc: #d6223c; }
  .plat[data-p="fb"] { --pc: #1877f2; }
  @media (max-width: 480px) { .plats { gap: 0; } .plat { padding: 9px 8px; font-size: 14px; gap: 6px; } }
  .tabs { display: flex; gap: 7px; flex-wrap: wrap; max-width: 1440px; margin: 12px auto 0; }
  .trow { display: flex; align-items: flex-start; gap: 10px; max-width: 1440px; margin: 12px auto 0; }
  .trow .tabs { flex: 1; margin: 0; }
  .tab { display: inline-flex; align-items: center; gap: 7px; background: var(--card);
    border: 1px solid var(--border); border-radius: 999px; padding: 6.5px 14px;
    font-size: 13px; color: var(--muted); cursor: pointer; user-select: none;
    transition: border-color .18s, background .18s, color .18s, transform .18s; }
  .tab:hover { border-color: var(--border-hi); color: var(--text); }
  .tab .cnt { font-family: var(--disp); font-weight: 600; font-size: 11px;
    background: var(--cnt-bg); padding: 1.5px 7.5px; border-radius: 99px;
    font-variant-numeric: tabular-nums; }
  .tab.on { color: var(--text);
    background: linear-gradient(135deg, rgba(185,138,240,.15), rgba(245,163,205,.15));
    border-color: rgba(131,68,209,.45); }
  .tab.on .cnt { background: rgba(131,68,209,.25); }
  body.dragging .tab.droppable { border-style: dashed; border-color: var(--accent); }
  .tab.over { background: rgba(131,68,209,.22); color: var(--text); transform: scale(1.07); }

  .chips { display: flex; gap: 6px; flex-wrap: wrap; max-width: 1440px; margin: 9px auto 0; align-items: center; }
  .chips .lbl { font-size: 12px; color: var(--faint); margin-right: 2px; }
  .chip2 { display: inline-flex; align-items: center; gap: 5.5px; background: var(--card);
    border: 1px solid var(--border); border-radius: 999px; padding: 4.5px 12px;
    font-size: 12px; color: var(--muted); cursor: pointer; user-select: none;
    transition: border-color .18s, color .18s, background .18s;
    font-variant-numeric: tabular-nums; }
  .chip2 .ic { width: 12.5px; height: 12.5px; }
  .chip2:hover { border-color: var(--border-hi); color: var(--text); }
  .chip2.on { border-color: rgba(163,71,156,.6); color: var(--orange); background: rgba(163,71,156,.08); }

  main { max-width: 1440px; margin: 22px auto; padding: 0 20px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(305px, 1fr)); gap: 18px; }

  .card { position: relative; background: var(--card); border: 1px solid var(--border);
    border-radius: 16px; overflow: hidden; display: flex; flex-direction: column;
    transition: transform .22s cubic-bezier(.2,.7,.3,1), border-color .22s, box-shadow .22s;
    animation: fadeUp .45s cubic-bezier(.2,.7,.3,1) both; }
  .card:hover { transform: translateY(-3px); border-color: var(--border-hi);
    box-shadow: 0 12px 32px var(--shadow); }
  .card.outlier::before { content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px;
    background: linear-gradient(90deg, var(--fire1), var(--fire2)); z-index: 2; }
  .card[draggable] { cursor: grab; }
  .card.lifting { opacity: .45; }
  .card.saved { border-color: var(--green); }
  @keyframes fadeUp { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }

  .embed { position: relative; width: 100%; aspect-ratio: 4/5; background: var(--embed); }
  .embed iframe { position: absolute; inset: 0; width: 100%; height: 100%; border: 0; }
  .embed .ph { position: absolute; inset: 0; display: grid; place-items: center;
    background: linear-gradient(110deg, var(--shim-a) 8%, var(--shim-b) 18%, var(--shim-a) 33%);
    background-size: 200% 100%; animation: shimmer 1.5s linear infinite; }
  .xcover { position: absolute; inset: 0; display: block; text-decoration: none; }
  .xcover img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .xgo { position: absolute; left: 10px; bottom: 10px; padding: 6px 11px; border-radius: 8px;
    background: rgba(0,0,0,.66); color: #fff; font-size: 12px; font-weight: 600; }
  .xcover:hover .xgo { background: #d6223c; }
  .embed .ph .ic { width: 30px; height: 30px; color: var(--ghost); stroke-width: 1.6; }
  @keyframes shimmer { to { background-position-x: -200%; } }

  .meta { padding: 13px 15px 14px; display: flex; flex-direction: column; gap: 9px; }
  .row1 { display: flex; align-items: center; gap: 7px; font-size: 13px; flex-wrap: wrap; }
  .handle { color: var(--ghost); cursor: grab; display: inline-flex; }
  .handle .ic { width: 13px; height: 13px; }
  .who { font-weight: 600; color: var(--accent); text-decoration: none; }
  .who:hover { text-decoration: underline; }
  .badge { display: inline-flex; align-items: center; gap: 4px; font-size: 10.5px; font-weight: 500;
    padding: 2.5px 8px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); }
  .badge .ic { width: 10.5px; height: 10.5px; }
  .badge.bnew { color: var(--pink); border-color: rgba(255,107,157,.45); background: rgba(255,107,157,.07); }
  .badge.bhorse { color: var(--orange); border-color: rgba(163,71,156,.45); background: rgba(163,71,156,.07); }
  .badge.bbait { color: var(--accent); border-color: rgba(131,68,209,.4); background: rgba(131,68,209,.07); }
  .date { margin-left: auto; color: var(--faint); font-size: 11px; font-variant-numeric: tabular-nums; }

  .nums { display: flex; gap: 6px; flex-wrap: wrap; }
  .num { display: inline-flex; align-items: center; gap: 5px; background: var(--inset);
    border: 1px solid var(--border); border-radius: 9px; padding: 5px 9px;
    font-size: 11px; color: var(--muted); }
  .num .ic { width: 11.5px; height: 11.5px; }
  .num b { font-family: var(--disp); color: var(--text); font-size: 12.5px; font-weight: 600;
    font-variant-numeric: tabular-nums; }
  .num.hot { border-color: rgba(192,58,131,.35); }
  .num.hot .ic, .num.hot b { color: var(--hot); }
  .num.x { border-color: rgba(163,71,156,.35); }
  .num.x .ic, .num.x b { color: var(--orange); }
  .num.er .ic, .num.er b { color: var(--green); }

  .cap { color: var(--muted); font-size: 12.5px; line-height: 1.55; display: -webkit-box;
    -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; cursor: pointer; }
  .cap.open { -webkit-line-clamp: unset; }
  .cap b { color: var(--text); font-weight: 600; }
  .ai { border-left: 2px solid var(--orange); background: rgba(163,71,156,.06);
    padding: 8px 11px; border-radius: 0 10px 10px 0; font-size: 12px; line-height: 1.65;
    color: var(--muted); }
  .ai b { color: var(--orange); font-weight: 600; }
  .mine { border-left: 2px solid var(--green); background: rgba(63,214,143,.06);
    padding: 8px 11px; border-radius: 0 10px 10px 0; font-size: 12px; line-height: 1.65;
    color: var(--muted); cursor: pointer; display: -webkit-box; -webkit-line-clamp: 4;
    -webkit-box-orient: vertical; overflow: hidden; white-space: pre-wrap; }
  .mine.open { -webkit-line-clamp: unset; }
  .mine b { color: var(--green); font-weight: 600; }

  .srow { display: flex; align-items: center; gap: 7px; }
  .srow label { font-size: 12px; color: var(--faint); }
  .status { flex: 1; padding: 6px 9px; font-size: 12.5px; }
  .status.s未处理 { color: var(--muted); }
  .status.s拍摄中 { color: var(--orange); border-color: rgba(163,71,156,.5); }
  .status.s已处理 { color: var(--green); border-color: rgba(63,214,143,.5); }
  .status.s跳过 { color: var(--red); border-color: rgba(255,92,92,.5); }
  .abtn { display: inline-flex; align-items: center; gap: 5px; background: var(--inset);
    color: var(--muted); border: 1px solid var(--border); border-radius: 9px;
    padding: 6px 10px; font-size: 11.5px; font-family: var(--font); cursor: pointer;
    text-decoration: none; transition: color .18s, border-color .18s, transform .1s; }
  .abtn .ic { width: 12px; height: 12px; }
  .abtn:hover { color: var(--accent); border-color: rgba(131,68,209,.5); }
  .abtn:active { transform: scale(.95); }

  .more { text-align: center; margin: 28px 0 44px; }
  .more button { background: var(--card); color: var(--accent); border: 1px solid var(--border);
    border-radius: 12px; padding: 11px 30px; font-size: 14px; font-family: var(--font);
    cursor: pointer; transition: border-color .18s, background .18s; }
  .more button:hover { border-color: var(--border-hi); background: var(--card-hi); }

  .empty { color: var(--faint); text-align: center; padding: 70px 0; display: flex;
    flex-direction: column; align-items: center; gap: 12px; font-size: 14px; }
  .empty .ic { width: 34px; height: 34px; stroke-width: 1.5; color: var(--ghost); }

  footer { color: var(--faint); font-size: 11px; text-align: center; padding: 22px; }

  #toast { position: fixed; bottom: 26px; left: 50%; transform: translateX(-50%) translateY(8px);
    background: var(--card-hi); border: 1px solid var(--border-hi); border-radius: 11px;
    padding: 11px 20px; font-size: 13px; display: none; z-index: 99; opacity: 0;
    box-shadow: 0 12px 32px var(--shadow); transition: opacity .2s, transform .2s; }
  #toast.show { display: block; opacity: 1; transform: translateX(-50%) translateY(0); }

  .theme { display: inline-flex; gap: 2px; padding: 3px; background: var(--card);
    border: 1px solid var(--border); border-radius: 10px; }
  .theme button { display: inline-flex; align-items: center; justify-content: center; width: 30px; height: 28px;
    border: 0; border-radius: 7px; background: transparent; color: var(--faint); cursor: pointer;
    transition: color .18s, background .18s; }
  .theme button:hover { color: var(--text); }
  .theme button[aria-pressed="true"] { background: var(--card-hi); color: var(--accent);
    box-shadow: inset 0 0 0 1px var(--border-hi); }
  .theme .ic { width: 15px; height: 15px; }
  @media (prefers-reduced-motion: reduce) {
    * { animation: none !important; transition: none !important; }
  }
__THEME__</style>
</head>
<body>
<svg style="display:none" xmlns="http://www.w3.org/2000/svg">
  <symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></symbol>
  <symbol id="i-moon" viewBox="0 0 24 24"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></symbol>
  <symbol id="i-monitor" viewBox="0 0 24 24"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8"/><path d="M12 17v4"/></symbol>
  <symbol id="i-flame" viewBox="0 0 24 24"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/></symbol>
  <symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></symbol>
  <symbol id="i-heart" viewBox="0 0 24 24"><path d="M19 14c1.49-1.46 3-3.21 3-5.5A5.5 5.5 0 0 0 16.5 3c-1.76 0-3 .5-4.5 2-1.5-1.5-2.74-2-4.5-2A5.5 5.5 0 0 0 2 8.5c0 2.29 1.51 4.04 3 5.5l7 7Z"/></symbol>
  <symbol id="i-msg" viewBox="0 0 24 24"><path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z"/></symbol>
  <symbol id="i-users" viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></symbol>
  <symbol id="i-trend" viewBox="0 0 24 24"><path d="M22 7l-8.5 8.5-5-5L2 17"/><path d="M16 7h6v6"/></symbol>
  <symbol id="i-zap" viewBox="0 0 24 24"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"/></symbol>
  <symbol id="i-star" viewBox="0 0 24 24"><path d="M12 2l2.9 6.9 7.1.6-5.4 4.7 1.6 7-6.2-3.7-6.2 3.7 1.6-7L2 9.5l7.1-.6z"/></symbol>
  <symbol id="i-magnet" viewBox="0 0 24 24"><path d="m6 15-4-4 6.75-6.77a7.79 7.79 0 0 1 11 11L13 22l-4-4 6.39-6.36a2.14 2.14 0 0 0-3-3L6 15"/><path d="m5 8 4 4"/><path d="m12 15 4 4"/></symbol>
  <symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></symbol>
  <symbol id="i-clip" viewBox="0 0 24 24"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><path d="M9 12h6"/><path d="M9 16h6"/></symbol>
  <symbol id="i-ext" viewBox="0 0 24 24"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></symbol>
  <symbol id="i-key" viewBox="0 0 24 24"><circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/></symbol>
  <symbol id="i-video" viewBox="0 0 24 24"><path d="m10 8 6 4-6 4Z"/><rect x="2" y="4" width="20" height="16" rx="3"/></symbol>
  <symbol id="i-image" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-5-5L5 21"/></symbol>
  <symbol id="i-layers" viewBox="0 0 24 24"><path d="M12 2 2 7l10 5 10-5-10-5z"/><path d="m2 17 10 5 10-5"/><path d="m2 12 10 5 10-5"/></symbol>
  <symbol id="i-grip" viewBox="0 0 24 24"><circle cx="9" cy="5" r="1"/><circle cx="9" cy="12" r="1"/><circle cx="9" cy="19" r="1"/><circle cx="15" cy="5" r="1"/><circle cx="15" cy="12" r="1"/><circle cx="15" cy="19" r="1"/></symbol>
  <symbol id="i-pct" viewBox="0 0 24 24"><path d="M19 5 5 19"/><circle cx="6.5" cy="6.5" r="2.5"/><circle cx="17.5" cy="17.5" r="2.5"/></symbol>
  <symbol id="i-mic" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><path d="M12 19v3"/></symbol>
</svg>
<header>
  <div class="hrow">
    <div class="brand">
      <div class="mark"><svg class="ic"><use href="#i-flame"/></svg></div>
      <h1>__BRAND__<small id="updated"></small></h1>
    </div>
    <div class="search"><svg class="ic"><use href="#i-search"/></svg>
      <input id="fSearch" placeholder="搜文案 / hashtag / 账号"></div>
    <select id="fComp"><option value="">全部账号</option></select>
    <select id="fSort">
      <option value="x">按 爆款倍数 (vs 自家平均)</option>
      <option value="score">按 Viral Score</option>
      <option value="er">按 Engagement Rate</option>
      <option value="comments">按 Comments</option>
      <option value="likes">按 Likes</option>
      <option value="date">按 最新日期</option>
    </select>
    <button class="btn" id="fVideo"><svg class="ic"><use href="#i-video"/></svg>只看视频</button>

    <a class="btn" href="team.html" target="_top" title="工作台"><svg class="ic"><use href="#i-users"/></svg>工作台</a>
  </div>
  <div class="plats" id="plats" role="tablist" aria-label="平台"></div>
  <div class="trow"><div class="tabs" id="tabs"></div>
    <div class="theme" role="group" aria-label="主题">
      <button type="button" data-t="light" title="浅色" aria-label="浅色"><svg class="ic"><use href="#i-sun"/></svg></button>
      <button type="button" data-t="dark" title="深色" aria-label="深色"><svg class="ic"><use href="#i-moon"/></svg></button>
      <button type="button" data-t="system" title="跟随系统" aria-label="跟随系统"><svg class="ic"><use href="#i-monitor"/></svg></button>
    </div>
  </div>
  <div class="chips" id="presets"></div>
  <div class="chips" id="trends"></div>
</header>
<main>
  <div class="grid" id="grid"></div>
  <div class="empty" id="empty" style="display:none"><svg class="ic"><use href="#i-search"/></svg>没有符合条件的帖子</div>
  <div class="more" id="moreWrap" style="display:none"><button id="moreBtn">载入更多</button></div>
</main>
<footer>数据来源 Supabase · __SYNC_DAY__自动更新 · 状态更改即时同步全团队 · IG 视频由 Instagram 官方 embed 播放 · 小红书和 Facebook 点封面看原帖</footer>
<div id="toast"></div>
<script id="data" type="application/json">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById('data').textContent);
const SUPA = '__SUPA_URL__';
const ANON = '__SUPA_ANON__';
const STATUSES = __STATUSES__;
document.getElementById('updated').textContent = '更新于 __UPDATED__';
const PAGE = 48;
let shown = PAGE;
let videoOnly = false;
let curTab = '全部';

const $ = id => document.getElementById(id);
const fmt = n => n >= 1e6 ? (n/1e6).toFixed(1)+'M' : n >= 1e3 ? (n/1e3).toFixed(1)+'K' : String(n);
const getKey = () => ANON;  // anon key is baked in — safe, can only change status
const I = n => '<svg class="ic"><use href="#i-' + n + '"/></svg>';
const esc = s => String(s).replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const byRec = {}; DATA.forEach(d => byRec[d.id] = d);
const TRENDS = __TRENDS__;
DATA.forEach(d => {
  d.days = d.date ? Math.max(0, Math.floor((Date.now() - new Date(d.date + 'T00:00:00')) / 864e5)) : null;
  d.horse = d.followers > 0 && d.followers < 50000 && ((d.x || 0) >= 2 || d.score >= 10);
});
const PRESETS = [
  { k: 'px', icon: 'trend', label: '真爆款 ×2+', f: d => (d.x || 0) >= 2 },
  { k: 'pn', icon: 'star', label: '近7天', f: d => d.days !== null && d.days <= 7 },
  { k: 'ph', icon: 'zap', label: '黑马', f: d => d.horse },
  { k: 'pb', icon: 'magnet', label: '引流帖', f: d => d.bait },
];
const presetOn = {};

function toast(msg, ok) {
  const t = $('toast'); t.textContent = msg; t.classList.add('show');
  t.style.borderColor = ok ? 'var(--green)' : 'var(--red)';
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), 2600);
}

// filters
// 平台 tab:一个平台一个。选了哪个会记住,也可以用网址 #ig / #xhs / #fb 直接打开
const PLATS = [['ig', 'Instagram'], ['xhs', '小红书'], ['fb', 'Facebook']];
const PLAT_NAME = Object.fromEntries(PLATS);
const platOf = d => d.plat;
let plat = 'ig';
try { plat = localStorage.getItem('vr-plat') || 'ig'; } catch (e) {}
if (PLATS.some(p => '#' + p[0] === location.hash)) plat = location.hash.slice(1);
if (!PLATS.some(p => p[0] === plat)) plat = 'ig';

function setPlat(p) {
  plat = p; shown = PAGE;
  try { localStorage.setItem('vr-plat', p); } catch (e) {}
  fillComps(); renderPlats(); renderTrends(); render();
  window.scrollTo(0, 0);
}

function renderPlats() {
  $('plats').innerHTML = '';
  PLATS.forEach(([k, label]) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'plat'; b.dataset.p = k;
    b.setAttribute('role', 'tab'); b.setAttribute('aria-selected', String(k === plat));
    b.innerHTML = label + ' <span class="cnt">' + DATA.filter(d => platOf(d) === k).length + '</span>';
    b.onclick = () => setPlat(k);
    $('plats').appendChild(b);
  });
}

// 账号下拉只放目前这个平台的账号
function fillComps() {
  const sel = $('fComp'); sel.innerHTML = '<option value="">全部账号</option>';
  [...new Set(DATA.filter(d => platOf(d) === plat).map(d => d.competitor))].sort().forEach(c => {
    const o = document.createElement('option'); o.value = c; o.textContent = '@' + c; sel.appendChild(o);
  });
}
fillComps();

function matchQ(d) {
  const q = ($('fSearch').value || '').trim().toLowerCase();
  return !q || (d.caption + ' ' + (d.tags || '') + ' ' + (d.transcript || '') + ' ' + (d.brk || '') + ' ' + d.competitor).toLowerCase().includes(q);
}

function basePool() {
  const c = $('fComp').value;
  return DATA.filter(d => platOf(d) === plat && (!c || d.competitor === c) && (!videoOnly || d.video)
    && matchQ(d) && PRESETS.every(p => !presetOn[p.k] || p.f(d)));
}

function filtered() {
  const s = $('fSort').value;
  let arr = basePool().filter(d => curTab === '全部' || d.status === curTab);
  const key = { score:'score', er:'er', comments:'comments', likes:'likes', x:'x' }[s];
  if (s === 'date') arr.sort((a,b) => (b.date||'').localeCompare(a.date||''));
  else arr.sort((a,b) => (b[key]||0) - (a[key]||0));
  return arr;
}

let dragRec = null;

function renderTabs() {
  const pool = basePool();
  const counts = { '全部': pool.length };
  STATUSES.forEach(s => counts[s] = pool.filter(d => d.status === s).length);
  $('tabs').innerHTML = '';
  ['全部', ...STATUSES].forEach(name => {
    const el = document.createElement('div');
    el.className = 'tab' + (curTab === name ? ' on' : '') + (name !== '全部' ? ' droppable' : '');
    el.innerHTML = esc(name) + ' <span class="cnt">' + counts[name] + '</span>';
    el.onclick = () => { curTab = name; shown = PAGE; render(); };
    if (name !== '全部') {
      el.ondragover = e => { if (dragRec) { e.preventDefault(); el.classList.add('over'); } };
      el.ondragleave = () => el.classList.remove('over');
      el.ondrop = e => {
        e.preventDefault(); el.classList.remove('over');
        const d = byRec[dragRec]; dragRec = null;
        if (d && d.status !== name) setStatus(d, name);
      };
    }
    $('tabs').appendChild(el);
  });
}

const io = new IntersectionObserver(entries => {
  entries.forEach(e => {
    if (e.isIntersecting) {
      const el = e.target, pid = el.dataset.pid;
      if (!el.querySelector('iframe')) {
        const f = document.createElement('iframe');
        f.src = 'https://www.instagram.com/p/' + pid + '/embed/';
        f.loading = 'lazy'; f.allow = 'autoplay; encrypted-media';
        el.appendChild(f);
      }
      io.unobserve(el);
    }
  });
}, { rootMargin: '400px' });

async function setStatus(d, val) {
  try {
    const r = await fetch(SUPA + '/rest/v1/posts?post_id=eq.' + encodeURIComponent(d.id), {
      method: 'PATCH',
      headers: { 'apikey': ANON, 'Content-Type': 'application/json', 'Prefer': 'return=minimal' },
      body: JSON.stringify({ status: val })
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    d.status = val;
    cacheStatus(d.id, val);
    toast('✓ @' + d.competitor + ' 已移到「' + val + '」', true);
  } catch (e) {
    toast('更新失败: ' + e.message + (String(e.message).includes('401') || String(e.message).includes('403') ? ' — 密钥无效?' : ''), false);
  }
  render();
}

// 小红书 / Facebook:封面图,点了去原帖(图片失效就露出后面的图标,不会破图)
function coverLink(d) {
  const img = d.thumb ? '<img src="' + esc(d.thumb) + '" alt="" loading="lazy" draggable="false" referrerpolicy="no-referrer" onerror="this.remove()">' : '';
  return '<a class="xcover" href="' + esc(d.url) + '" target="_blank" rel="noopener" draggable="false">' + img
    + '<span class="xgo">' + (d.video ? '▶ ' : '') + '去' + (d.plat === 'fb' ? ' Facebook ' : '小红书') + (d.video ? '看视频' : '看图文') + '</span></a>';
}

function card(d, idx) {
  const el = document.createElement('div');
  el.className = 'card' + ((d.x || 0) >= 2 ? ' outlier' : '');
  el.style.animationDelay = Math.min(idx % PAGE, 14) * 30 + 'ms';
  el.draggable = true;
  el.ondragstart = e => {
    dragRec = d.id;
    e.dataTransfer.effectAllowed = 'move';
    el.classList.add('lifting');
    document.body.classList.add('dragging');
  };
  el.ondragend = () => {
    el.classList.remove('lifting');
    document.body.classList.remove('dragging');
    dragRec = null;
  };
  const typeIcon = d.video ? 'video' : (d.type === 'Carousel' ? 'layers' : 'image');
  const days = d.days, horse = d.horse;
  const ago = days === null ? '' : (days === 0 ? '今天' : days + '天前');
  const lines = (d.caption || '').split('\\n').map(l => l.trim()).filter(Boolean);
  const hook = lines[0] || '';
  const tr = (d.transcript && d.transcript !== '(转录失败)' && d.transcript !== '(无口播内容)') ? d.transcript : '';
  el.innerHTML = `
    <div class="embed" data-pid="${d.id}"><div class="ph"><svg class="ic"><use href="#i-${typeIcon}"/></svg></div>${d.plat !== 'ig' ? coverLink(d) : ''}</div>
    <div class="meta">
      <div class="row1">
        <span class="handle" title="拖到上方 tab 即可归类">${I('grip')}</span>
        <a class="who" href="${esc(d.purl)}" target="_blank" rel="noopener">@${esc(d.competitor)}</a>
        <span class="badge">${d.type || '-'}</span>
        ${days !== null && days <= 7 ? '<span class="badge bnew">' + I('star') + '新帖</span>' : ''}
        ${horse ? '<span class="badge bhorse">' + I('zap') + '黑马</span>' : ''}
        ${d.bait ? '<span class="badge bbait" title="「留言XX」引流打法 — 评论被引流放大,漏斗设计值得学">' + I('magnet') + '引流</span>' : ''}
        <span class="date" title="${d.date || ''}">${ago}</span>
      </div>
      <div class="nums">
        <span class="num hot" title="Viral Score">${I('flame')}<b>${d.score}</b></span>
        ${(d.x || 0) >= 2 ? '<span class="num x" title="是自家平均热度的多少倍">' + I('trend') + '<b>×' + d.x + '</b></span>' : ''}
        <span class="num er" title="Engagement Rate">${I('pct')}<b>${d.er}%</b></span>
        <span class="num" title="Likes">${I('heart')}<b>${d.likes > 0 ? fmt(d.likes) : '隐藏'}</b></span>
        <span class="num" title="Comments">${I('msg')}<b>${fmt(d.comments)}</b></span>
        <span class="num" title="Followers">${I('users')}<b>${fmt(d.followers)}</b></span>
      </div>
      <div class="cap" onclick="this.classList.toggle('open')"></div>
      ${d.brk ? '<div class="ai" onclick="this.classList.toggle(&quot;open&quot;)"></div>' : ''}
      ${d.my ? '<div class="mine" onclick="this.classList.toggle(&quot;open&quot;)"></div>' : ''}
      <div class="srow"><label>状态</label><select class="status btn s${d.status}"></select>
        <button class="abtn copy" title="复制完整文案">${I('copy')}文案</button>
        ${tr ? '<button class="abtn mic" title="复制视频口播逐字稿">' + I('mic') + '口播</button>' : ''}
        ${d.my ? '<button class="abtn minec" title="复制我的改写口播稿(可直接拍)">' + I('mic') + '我的稿</button>' : ''}
        <button class="abtn brief" title="复制拍摄 Brief(数据+Hook+AI拆解+我的稿+口播稿+文案)">${I('clip')}Brief</button>
        <a class="abtn" href="${esc(d.url)}" target="_blank" rel="noopener" title="打开 ${PLAT_NAME[d.plat]} 原帖">${I('ext')}</a></div>
    </div>`;
  const capEl = el.querySelector('.cap');
  const restTxt = lines.slice(1).join('\\n');
  capEl.innerHTML = hook ? '<b>' + esc(hook) + '</b>' + (restTxt ? '<br>' + esc(restTxt).replace(/\\n/g, '<br>') : '') : '';
  const aiEl = el.querySelector('.ai');
  if (aiEl) aiEl.innerHTML = '<b>💡 AI 拆解</b><br>' + esc(d.brk).split(String.fromCharCode(10)).join('<br>');
  const myEl = el.querySelector('.mine');
  if (myEl) myEl.innerHTML = '<b>🎬 我的版本(可直接拍)</b><br>' + esc(d.my).split(String.fromCharCode(10)).join('<br>');
  const sel = el.querySelector('.status');
  STATUSES.forEach(s => { const o = document.createElement('option'); o.value = s; o.textContent = s; sel.appendChild(o); });
  sel.value = d.status;
  sel.onchange = () => setStatus(d, sel.value);
  el.querySelector('.copy').onclick = () =>
    navigator.clipboard.writeText(d.caption || '').then(() => toast('✓ 文案已复制', true));
  const micBtn = el.querySelector('.mic');
  if (micBtn) micBtn.onclick = () =>
    navigator.clipboard.writeText(tr).then(() => toast('✓ 口播稿已复制', true));
  const mineBtn = el.querySelector('.minec');
  if (mineBtn) mineBtn.onclick = () =>
    navigator.clipboard.writeText(d.my).then(() => toast('✓ 我的改写稿已复制', true));
  el.querySelector('.brief').onclick = () => {
    const NL = String.fromCharCode(10);
    const parts = ['🎬 爆款参考 @' + d.competitor + ((d.x || 0) >= 2 ? '(自家平均 ×' + d.x + ')' : ''),
      '📊 🔥' + d.score + ' | ER ' + d.er + '% | ❤️ ' + (d.likes > 0 ? fmt(d.likes) : '隐藏') +
      ' | 💬 ' + fmt(d.comments) + ' | 👥 ' + fmt(d.followers) + (ago ? ' | ' + ago : ''),
      '🔗 ' + d.url, '✍️ Hook: ' + hook];
    if (d.brk) parts.push('——— AI 拆解 ———', d.brk);
    if (d.my) parts.push('——— 我的版本(可直接拍)———', d.my);
    if (tr) parts.push('——— 竞对原口播稿 ———', tr);
    parts.push('——— 完整文案 ———', d.caption || '');
    navigator.clipboard.writeText(parts.join(NL)).then(() => toast('✓ Brief 已复制,可直接发给拍摄/剪辑', true));
  };
  if (d.plat === 'ig') io.observe(el.querySelector('.embed'));  // 其他平台没有 embed,用封面图
  return el;
}

function render() {
  renderTabs();
  const arr = filtered();
  const grid = $('grid'); grid.innerHTML = '';
  arr.slice(0, shown).forEach((d, i) => grid.appendChild(card(d, i)));
  $('empty').style.display = arr.length ? 'none' : '';
  $('moreWrap').style.display = arr.length > shown ? '' : 'none';
}


function applyStatusCache() {
  try {
    const c = JSON.parse(localStorage.getItem('st_cache') || '{}');
    Object.keys(c).forEach(rid => { const d = byRec[rid]; if (d) d.status = c[rid]; });
  } catch (e) {}
}

function cacheStatus(rid, val) {
  try {
    const c = JSON.parse(localStorage.getItem('st_cache') || '{}');
    c[rid] = val; localStorage.setItem('st_cache', JSON.stringify(c));
  } catch (e) {}
}

// live status refresh (so weekly-baked page shows current statuses)
async function refreshStatuses() {
  applyStatusCache(); render();  // last-known statuses first
  if (Date.now() - (+localStorage.getItem('st_ts') || 0) < 600000) return;  // 10-min throttle
  localStorage.setItem('st_ts', String(Date.now()));
  const fresh = {};
  try {
    const r = await fetch(SUPA + '/rest/v1/posts?select=post_id,status', { headers: { 'apikey': ANON } });
    if (!r.ok) return;
    (await r.json()).forEach(row => {
      const d = byRec[row.post_id];
      if (d) d.status = row.status || '未处理';
      if (row.status && row.status !== '未处理') fresh[row.post_id] = row.status;
    });
    localStorage.setItem('st_cache', JSON.stringify(fresh));
    render();
  } catch (e) {}
}

['fComp','fSort'].forEach(id => $(id).onchange = () => { shown = PAGE; render(); });
$('fSearch').oninput = () => { shown = PAGE; render(); };
$('fVideo').onclick = () => { videoOnly = !videoOnly; $('fVideo').classList.toggle('on', videoOnly); shown = PAGE; render(); };
$('moreBtn').onclick = () => { shown += PAGE; render(); };

// preset quick filters
$('presets').innerHTML = '<span class="lbl">快筛</span>';
PRESETS.forEach(p => {
  const c = document.createElement('span'); c.className = 'chip2';
  c.innerHTML = I(p.icon) + esc(p.label);
  c.onclick = () => { presetOn[p.k] = !presetOn[p.k]; c.classList.toggle('on', presetOn[p.k]); shown = PAGE; render(); };
  $('presets').appendChild(c);
});

// trending hashtags among outlier posts
function renderTrends() {
  const list = TRENDS[plat] || [];
  $('trends').style.display = list.length ? '' : 'none';
  $('trends').innerHTML = '<span class="lbl">爆款热词</span>';
  list.forEach(([tag, n]) => {
    const c = document.createElement('span'); c.className = 'chip2';
    c.textContent = '#' + tag + ' ' + n;
    c.onclick = () => { $('fSearch').value = $('fSearch').value === tag ? '' : tag; shown = PAGE; render(); };
    $('trends').appendChild(c);
  });
}
renderPlats();
renderTrends();

render();
refreshStatuses();
</script>
<script>
(function () {
  var bs = document.querySelectorAll('.theme button');
  function mark() { bs.forEach(function (b) { b.setAttribute('aria-pressed', String(b.getAttribute('data-t') === vrTheme.get())); }); }
  bs.forEach(function (b) { b.addEventListener('click', function () { vrTheme.set(b.getAttribute('data-t')); }); });
  document.addEventListener('themechange', mark);
  mark();
})();
</script>
</body>
</html>
"""


TEAM_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<script>
/* 主题:light(默认)/ dark / system,存在 localStorage 'vr-theme',整个网站共用 */
(function () {
  var KEY = 'vr-theme', root = document.documentElement, pref = 'light';
  try { pref = localStorage.getItem(KEY) || 'light'; } catch (e) {}
  var mq = window.matchMedia ? matchMedia('(prefers-color-scheme: dark)') : null;
  function apply() {
    var dark = pref === 'dark' || (pref === 'system' && mq && mq.matches);
    root.setAttribute('data-theme', dark ? 'dark' : 'light');
    root.setAttribute('data-theme-pref', pref);
  }
  function changed() { apply(); document.dispatchEvent(new Event('themechange')); }
  apply();
  window.vrTheme = {
    get: function () { return pref; },
    set: function (v) { pref = v; try { localStorage.setItem(KEY, v); } catch (e) {} changed(); }
  };
  if (mq && mq.addEventListener) mq.addEventListener('change', function () { if (pref === 'system') changed(); });
  window.addEventListener('storage', function (e) { if (e.key === KEY) { pref = e.newValue || 'light'; changed(); } });
})();
</script>
<title>工作台</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
__FONTS__
<style>
  * { box-sizing:border-box; margin:0; padding:0; }
  body { background:var(--bg); color:var(--text); font-family:var(--font); -webkit-font-smoothing:antialiased; }
  ::selection { background:rgba(131,68,209,.3); }
  ::-webkit-scrollbar { width:10px; } ::-webkit-scrollbar-thumb { background:var(--scroll); border-radius:8px; }
  :focus-visible { outline:2px solid var(--accent); outline-offset:2px; border-radius:6px; }
  .ic { width:14px; height:14px; stroke:currentColor; stroke-width:2; stroke-linecap:round; stroke-linejoin:round; fill:none; flex:none; }

  header { position:sticky; top:0; z-index:50; background:var(--header-bg);
    backdrop-filter:blur(14px); border-bottom:1px solid var(--border); padding:13px 20px; }
  .hrow { display:flex; flex-wrap:wrap; gap:10px; align-items:center; max-width:1200px; margin:0 auto; }
  .brand { display:flex; align-items:center; gap:10px; margin-right:auto; }
  .mark { width:31px; height:31px; border-radius:9px; display:grid; place-items:center;
    background:linear-gradient(135deg,var(--fire1),var(--fire2)); box-shadow:0 4px 16px rgba(131,68,209,.35); }
  .mark .ic { width:17px; height:17px; color:#fff; }
  h1 { font-family:var(--disp); font-size:16.5px; font-weight:700; line-height:1.15; }
  h1 small { display:block; color:var(--faint); font-family:var(--font); font-weight:400; font-size:10.5px; }
  .me { display:flex; align-items:center; gap:8px; font-size:13px; color:var(--muted); cursor:pointer;
    background:var(--card); border:1px solid var(--border); border-radius:10px; padding:7px 12px;
    transition:border-color .18s; }
  .me:hover { border-color:var(--border-hi); }
  .me b { color:var(--text); }

  nav { display:flex; gap:7px; max-width:1200px; margin:12px auto 0; flex-wrap:wrap; }
  .ntab { display:inline-flex; align-items:center; gap:7px; background:var(--card);
    border:1px solid var(--border); border-radius:999px; padding:7px 16px; font-size:13.5px;
    color:var(--muted); cursor:pointer; user-select:none; transition:all .18s; }
  .ntab:hover { border-color:var(--border-hi); color:var(--text); }
  .ntab.on { color:var(--text); background:linear-gradient(135deg,rgba(185,138,240,.15),rgba(245,163,205,.15));
    border-color:rgba(131,68,209,.45); }

  main { max-width:1200px; margin:22px auto; padding:0 20px; }
  .page { display:none; } .page.on { display:block; }

  .stats { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:18px; }
  .stat { flex:1; min-width:130px; background:var(--card); border:1px solid var(--border);
    border-radius:14px; padding:14px 16px; }
  .stat .v { font-family:var(--disp); font-size:26px; font-weight:700; font-variant-numeric:tabular-nums; }
  .stat .l { color:var(--faint); font-size:12px; margin-top:2px; }
  .stat.sh .v { color:var(--orange); } .stat.dn .v { color:var(--green); } .stat.pd .v { color:var(--accent); }

  section { background:var(--card); border:1px solid var(--border); border-radius:16px;
    padding:16px 18px; margin-bottom:16px; }
  section h2 { font-size:14px; font-weight:600; display:flex; align-items:center; gap:8px; margin-bottom:12px; }
  section h2 .ic { color:var(--orange); }
  section h2 small { color:var(--faint); font-weight:400; font-size:11.5px; margin-left:auto; }
  .row { display:flex; align-items:center; gap:10px; padding:10px 0; border-top:1px solid var(--border);
    font-size:13px; flex-wrap:wrap; }
  .row .hookline { flex:1; min-width:200px; color:var(--text); overflow:hidden; text-overflow:ellipsis;
    white-space:nowrap; }
  .row .hookline small { color:var(--faint); display:block; font-size:11px; margin-top:1px; }
  .row .who2 { color:var(--accent); text-decoration:none; font-weight:600; font-size:12px; white-space:nowrap; }
  .xb { font-family:var(--disp); font-weight:600; font-size:11px; color:var(--orange);
    border:1px solid rgba(163,71,156,.4); background:rgba(163,71,156,.07); border-radius:99px;
    padding:2px 8px; white-space:nowrap; }
  .pill { display:inline-flex; align-items:center; gap:4px; background:var(--inset); color:var(--muted);
    border:1px solid var(--border); border-radius:9px; padding:5.5px 10px; font-size:11.5px;
    cursor:pointer; text-decoration:none; font-family:var(--font); transition:all .18s; white-space:nowrap; }
  .pill .ic { width:11px; height:11px; }
  .pill:hover { color:var(--accent); border-color:rgba(131,68,209,.5); }
  .pill.ok:hover { color:var(--green); border-color:rgba(63,214,143,.5); }
  .pill.bad:hover { color:var(--red); border-color:rgba(255,92,92,.5); }
  .none { color:var(--faint); font-size:13px; padding:14px 0 6px; }

  .act { display:flex; gap:9px; padding:7px 0; border-top:1px solid var(--border);
    font-size:12.5px; color:var(--muted); }
  .act time { color:var(--faint); font-variant-numeric:tabular-nums; white-space:nowrap; }
  .act b { color:var(--text); font-weight:600; }
  .act .to { color:var(--orange); }

  #radarWrap { height:calc(100vh - 150px); min-height:500px; border:1px solid var(--border);
    border-radius:16px; overflow:hidden; }
  #radarWrap iframe { width:100%; height:100%; border:0; }

  .sop { max-width:820px; }
  .sop h3 { font-size:15px; margin:22px 0 10px; display:flex; gap:8px; align-items:center; }
  .sop h3 .ic { color:var(--orange); }
  .sop ol { margin:0 0 8px 22px; color:var(--muted); font-size:13.5px; line-height:1.9; }
  .sop ol b { color:var(--text); }
  .sop p { color:var(--muted); font-size:13px; line-height:1.7; margin-bottom:6px; }
  .sop table { border-collapse:collapse; font-size:13px; margin:8px 0; }
  .sop td, .sop th { border:1px solid var(--border); padding:7px 14px; color:var(--muted); }
  .sop th { color:var(--text); background:var(--card-hi); }

  #mission { border:1px solid rgba(131,68,209,.35); border-radius:16px; padding:15px 18px;
    margin-bottom:14px; background:linear-gradient(135deg,rgba(185,138,240,.10),rgba(245,163,205,.10)); }
  #mission .mt { font-weight:600; font-size:14px; display:flex; gap:8px; align-items:center; }
  #mission .mt .ic { color:var(--orange); }
  #mission .md { color:var(--muted); font-size:12.5px; margin-top:5px; line-height:1.6; }
  #mission .md b { color:var(--text); font-family:var(--disp); }
  #overlay { position:fixed; inset:0; background:var(--overlay); backdrop-filter:blur(6px);
    z-index:200; display:none; place-items:center; }
  #overlay.show { display:grid; }
  .obox { background:var(--card); border:1px solid var(--border-hi); border-radius:18px;
    padding:28px 30px; width:min(92vw,380px); }
  .obox h2 { font-family:var(--disp); font-size:18px; margin-bottom:6px; }
  .obox p { color:var(--muted); font-size:13px; margin-bottom:16px; }
  .obox input, .obox select { width:100%; background:var(--inset); color:var(--text);
    border:1px solid var(--border); border-radius:10px; padding:10px 13px; font-size:14px;
    font-family:var(--font); margin-bottom:11px; }
  .obox input:focus, .obox select:focus { border-color:var(--accent); outline:none; }
  .obox button { width:100%; background:linear-gradient(135deg,var(--fire1),var(--fire2));
    color:#fff; border:0; border-radius:10px; padding:11px; font-size:14px; font-weight:600;
    font-family:var(--font); cursor:pointer; }
  .obox button:active { transform:scale(.98); }

  #toast { position:fixed; bottom:26px; left:50%; transform:translateX(-50%) translateY(8px);
    background:var(--card-hi); border:1px solid var(--border-hi); border-radius:11px;
    padding:11px 20px; font-size:13px; display:none; z-index:300; opacity:0;
    box-shadow:0 12px 32px var(--shadow); transition:opacity .2s, transform .2s; }
  #toast.show { display:block; opacity:1; transform:translateX(-50%) translateY(0); }
  .theme { display: inline-flex; gap: 2px; padding: 3px; background: var(--card);
    border: 1px solid var(--border); border-radius: 10px; }
  .theme button { display: inline-flex; align-items: center; justify-content: center; width: 30px; height: 28px;
    border: 0; border-radius: 7px; background: transparent; color: var(--faint); cursor: pointer;
    transition: color .18s, background .18s; }
  .theme button:hover { color: var(--text); }
  .theme button[aria-pressed="true"] { background: var(--card-hi); color: var(--accent);
    box-shadow: inset 0 0 0 1px var(--border-hi); }
  .theme .ic { width: 15px; height: 15px; }
  @media (prefers-reduced-motion: reduce) { * { animation:none!important; transition:none!important; } }
__THEME__</style>
</head>
<body>
<svg style="display:none" xmlns="http://www.w3.org/2000/svg">
  <symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></symbol>
  <symbol id="i-moon" viewBox="0 0 24 24"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></symbol>
  <symbol id="i-monitor" viewBox="0 0 24 24"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8"/><path d="M12 17v4"/></symbol>
  <symbol id="i-flame" viewBox="0 0 24 24"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/></symbol>
  <symbol id="i-user" viewBox="0 0 24 24"><path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></symbol>
  <symbol id="i-clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/></symbol>
  <symbol id="i-check" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></symbol>
  <symbol id="i-x" viewBox="0 0 24 24"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></symbol>
  <symbol id="i-ext" viewBox="0 0 24 24"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></symbol>
  <symbol id="i-video" viewBox="0 0 24 24"><path d="m10 8 6 4-6 4Z"/><rect x="2" y="4" width="20" height="16" rx="3"/></symbol>
  <symbol id="i-book" viewBox="0 0 24 24"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></symbol>
  <symbol id="i-radar" viewBox="0 0 24 24"><path d="M19.07 4.93A10 10 0 0 0 6.99 3.34"/><path d="M4 6h.01"/><path d="M2.29 9.62A10 10 0 1 0 21.31 8.35"/><path d="M16.24 7.76A6 6 0 1 0 8.23 16.67"/><path d="M12 18h.01"/><path d="M17.99 11.66A6 6 0 0 1 15.77 16.67"/><circle cx="12" cy="12" r="2"/><path d="m13.41 10.59 5.66-5.66"/></symbol>
  <symbol id="i-arrow" viewBox="0 0 24 24"><path d="M5 12h14"/><path d="m12 5 7 7-7 7"/></symbol>
</svg>
<header>
  <div class="hrow">
    <div class="brand">
      <div class="mark"><svg class="ic"><use href="#i-flame"/></svg></div>
      <h1>工作台<small id="updated"></small></h1>
    </div>
    <div class="theme" role="group" aria-label="主题">
      <button type="button" data-t="light" title="浅色" aria-label="浅色"><svg class="ic"><use href="#i-sun"/></svg></button>
      <button type="button" data-t="dark" title="深色" aria-label="深色"><svg class="ic"><use href="#i-moon"/></svg></button>
      <button type="button" data-t="system" title="跟随系统" aria-label="跟随系统"><svg class="ic"><use href="#i-monitor"/></svg></button>
    </div>
    <div class="me" id="meBtn" title="点击修改身份">
      <svg class="ic"><use href="#i-user"/></svg><span id="meLabel">未登记</span>
    </div>
  </div>
  <nav>
    <div class="ntab on" data-p="work"><svg class="ic"><use href="#i-clock"/></svg>今日工作</div>
    <div class="ntab" data-p="radar"><svg class="ic"><use href="#i-radar"/></svg>爆款雷达</div>
    <div class="ntab" data-p="sop"><svg class="ic"><use href="#i-book"/></svg>SOP</div>
  </nav>
</header>
<main>
  <div class="page on" id="p-work">
    <div id="mission"></div>
    <div class="stats">
      <div class="stat pd"><div class="v" id="stPending">–</div><div class="l">未处理(待挑选)</div></div>
      <div class="stat sh"><div class="v" id="stShoot">–</div><div class="l">拍摄中</div></div>
      <div class="stat dn"><div class="v" id="stDone">–</div><div class="l">已处理</div></div>
    </div>
    <section id="secShoot">
      <h2><svg class="ic"><use href="#i-video"/></svg>拍摄中队列<small>做完一条,点「完成」</small></h2>
      <div id="shootList"></div>
    </section>
    <section id="secPick">
      <h2><svg class="ic"><use href="#i-flame"/></svg>本周待挑选爆款 Top 8<small>看中就点「选中拍摄」,细看去爆款雷达</small></h2>
      <div id="pickList"></div>
    </section>
  </div>
  <div class="page" id="p-radar"><div id="radarWrap"></div></div>
  <div class="page sop" id="p-sop">
    <section>
      <h3><svg class="ic"><use href="#i-flame"/></svg>SOP-01 · Marketer 每周选题流程(周一,约30分钟)</h3>
      <ol>
        <li>打开<b>爆款雷达</b>,点快筛「<b>真爆款 ×2+</b>」+「<b>近7天</b>」</li>
        <li>看「爆款热词」确认本周主题方向(热词越多的主题越优先)</li>
        <li>挑 <b>3–5 条</b>适合改编的。标准:话题跟我们相关 / Hook 可复制 / 我们拍得出来</li>
        <li>每条点「<b>Brief</b>」复制 → 发到拍摄群</li>
        <li>把选中的卡片<b>拖到「拍摄中」</b></li>
        <li>明显不适合的拖「跳过」,保持未处理越少越好</li>
      </ol>
    </section>
    <section>
      <h3><svg class="ic"><use href="#i-video"/></svg>SOP-02 · Content Creator 拍摄改编流程(每条 ≤1天)</h3>
      <ol>
        <li>打开工作台「<b>今日工作</b>」,看拍摄中队列,从最旧的开始</li>
        <li>打开原帖看 <b>3 遍</b>:第1遍看整体 / 第2遍拆 Hook(前3秒为什么让人停下) / 第3遍记结构(几个镜头、什么节奏)</li>
        <li><b>改编不照抄</b>:换成我们的案例、口吻、行业。保留结构,替换内容</li>
        <li>拍摄 → 剪辑。<b>前3秒必须有钩子</b>,字幕开头即出</li>
        <li>发布后回到工作台,该条点「<b>完成</b>」</li>
      </ol>
    </section>
    <section>
      <h3><svg class="ic"><use href="#i-book"/></svg>SOP-03 · 状态定义(团队统一语言)</h3>
      <table>
        <tr><th>状态</th><th>意思</th><th>谁负责改</th></tr>
        <tr><td>未处理</td><td>还没人筛选过</td><td>Marketer 每周清理</td></tr>
        <tr><td>拍摄中</td><td>已选中,正在改编/拍摄/剪辑</td><td>Marketer 选中时拖入</td></tr>
        <tr><td>已处理</td><td>已发布或已完成改编</td><td>Creator 完成时点</td></tr>
        <tr><td>跳过</td><td>不适合我们,不再考虑</td><td>任何人</td></tr>
      </table>
    </section>
    <section>
      <h3><svg class="ic"><use href="#i-radar"/></svg>SOP-04 · 看到「引流」标签的帖子怎么学</h3>
      <p>带「引流」标的帖子,重点<b>不是内容,是漏斗</b>。记录三件事:</p>
      <ol>
        <li>留言<b>关键词</b>是什么?(例:留言「Start」)</li>
        <li>送的<b>诱饵</b>是什么?(模板 / 课程 / 清单)</li>
        <li>之后导去<b>哪里</b>?(DM 自动回复 → 链接 → 报名页)</li>
      </ol>
      <p>好的打法直接抄结构,用我们的 GHL / ManyChat 实现。</p>
    </section>
    <section>
      <h3><svg class="ic"><use href="#i-user"/></svg>SOP-05 · 竞对名单管理(发现好账号就加进来)</h3>
      <ol>
        <li>打开 Supabase「<b>competitors</b>」表,加一行</li>
        <li><b>Username</b>:贴账号名或 IG <b>主页</b>链接都行(带 ?igsh= 参数没关系;不要贴帖子链接)</li>
        <li><b>Tracker</b>:选 IG Competitors 或 AI Competitors</li>
        <li><b>Active</b>:打勾✅ — <b>没勾不会抓</b></li>
        <li>每周一自动生效;停止追踪 = 取消勾,不用删行</li>
      </ol>
      <p>加账号的标准:跟我们领域相关 / 内容有爆款相 / 值得学。发现雷达里某账号长期没爆款,把它 Active 取消,腾出额度换新的。</p>
    </section>
    <section>
      <h3><svg class="ic"><use href="#i-user"/></svg>SOP-06 · 第一次设置 & 常见问题</h3>
      <ol>
        <li><b>登记身份:</b>第一次打开工作台会弹「你是谁」→ 输名字、选角色。这决定你看到的任务卡和排版</li>
        <li><b>直接改状态:</b>雷达里把卡片拖到上方分类,或用卡片下拉选。看到绿色 ✓ 就成了。<b>不需要输任何密钥</b> —— 这套系统天生只允许改状态,改不了别的数据,所以安全无需登录</li>
      </ol>
      <p><b>常见问题:</b></p>
      <table>
        <tr><th>现象</th><th>原因</th><th>解决</th></tr>
        <tr><td>改了状态没反应 / 报错</td><td>网络断了,或页面是旧版</td><td>刷新页面(Ctrl+Shift+R)再试</td></tr>
        <tr><td>队友改的状态我看不到</td><td>页面最多 10 分钟同步一次</td><td>刷新页面即可;自己的改动是即时的</td></tr>
        <tr><td>网页打不开 / 数据是空的</td><td>每周自动更新那天可能还在跑</td><td>等 1 小时后再开;还不行找老板看 GitHub Actions</td></tr>
      </table>
      <p>状态存在云端(Supabase),换电脑、关机都不会丢,全团队实时共享。</p>
    </section>
  </div>
</main>
<div id="overlay"><div class="obox">
  <h2>👋 你是谁?</h2>
  <p>登记一次,方便团队知道是谁在操作。</p>
  <input id="oName" placeholder="你的名字" maxlength="20">
  <select id="oRole">
    <option value="Marketer">Marketer(选题/投放)</option>
    <option value="Content Creator">Content Creator(拍摄/剪辑)</option>
    <option value="Boss">Boss</option>
  </select>
  <button id="oSave">进入工作台</button>
</div></div>
<div id="toast"></div>
<script id="data" type="application/json">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById('data').textContent);
const SUPA = '__SUPA_URL__';
const ANON = '__SUPA_ANON__';
document.getElementById('updated').textContent = '数据更新于 __UPDATED__';

const $ = id => document.getElementById(id);
const I = n => '<svg class="ic"><use href="#i-' + n + '"/></svg>';
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = n => n >= 1e6 ? (n/1e6).toFixed(1)+'M' : n >= 1e3 ? (n/1e3).toFixed(1)+'K' : String(n);
const getKey = () => ANON;  // anon key is baked in — safe, can only change status
const firstLine = c => ((c || '').split('\\n').map(l => l.trim()).filter(Boolean)[0] || '(无文案)');
const byRec = {}; DATA.forEach(d => byRec[d.id] = d);

function toast(msg, ok) {
  const t = $('toast'); t.textContent = msg; t.classList.add('show');
  t.style.borderColor = ok ? 'var(--green)' : 'var(--red)';
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), 2600);
}

// ---- mission card ----
function renderMission() {
  const role = localStorage.getItem('tm_role') || '';
  const name = localStorage.getItem('tm_name') || '';
  const pend = DATA.filter(d => d.status === '未处理').length;
  const hot = DATA.filter(d => d.status === '未处理' && (d.x || 0) >= 2).length;
  const queue = DATA.filter(d => d.status === '拍摄中').length;
  const done = DATA.filter(d => d.status === '已处理').length;
  const m = $('mission');
  if (role === 'Marketer') {
    m.innerHTML = '<div class="mt">' + I('flame') + esc(name) + ',任务:从待挑选里选出值得拍的</div>'
      + '<div class="md">待挑选 <b>' + pend + '</b> 条(其中真爆款 ×2+ 有 <b>' + hot + '</b> 条)'
      + ' · 从下面清单直接选,或去雷达细看</div>';
  } else if (role === 'Content Creator') {
    m.innerHTML = '<div class="mt">' + I('video') + esc(name) + ',任务:清空拍摄中队列</div>'
      + '<div class="md">队列还有 <b>' + queue + '</b> 条待做 · 已完成共 <b>' + done + '</b> 条</div>';
  } else {
    m.innerHTML = '<div class="mt">' + I('flame') + '团队概览</div>'
      + '<div class="md">待挑选 <b>' + pend + '</b> 条 · 拍摄中 <b>' + queue + '</b> 条 · 已完成 <b>' + done + '</b> 条</div>';
  }
}

function orderSections() {
  // Marketer sees picks first; Creator sees shooting queue first
  if ((localStorage.getItem('tm_role') || '') === 'Marketer') {
    $('secShoot').parentNode.insertBefore($('secPick'), $('secShoot'));
  } else {
    $('secPick').parentNode.insertBefore($('secShoot'), $('secPick'));
  }
}

// ---- identity ----
function meLabel() {
  const n = localStorage.getItem('tm_name'), r = localStorage.getItem('tm_role');
  $('meLabel').innerHTML = n ? '<b>' + esc(n) + '</b>&nbsp;· ' + esc(r || '') : '未登记';
}
function showOverlay() {
  $('oName').value = localStorage.getItem('tm_name') || '';
  $('oRole').value = localStorage.getItem('tm_role') || 'Marketer';
  $('overlay').classList.add('show');
}
$('oSave').onclick = () => {
  const n = $('oName').value.trim();
  if (!n) { $('oName').focus(); return; }
  localStorage.setItem('tm_name', n);
  localStorage.setItem('tm_role', $('oRole').value);
  $('overlay').classList.remove('show');
  meLabel(); orderSections(); renderMission();
  refreshStatuses();
};
$('meBtn').onclick = showOverlay;
meLabel();
if (!localStorage.getItem('tm_name')) showOverlay();

// ---- tabs ----
document.querySelectorAll('.ntab').forEach(t => t.onclick = () => {
  document.querySelectorAll('.ntab').forEach(x => x.classList.toggle('on', x === t));
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('on', p.id === 'p-' + t.dataset.p));
  if (t.dataset.p === 'radar' && !$('radarWrap').querySelector('iframe')) {
    const f = document.createElement('iframe'); f.src = 'index.html'; $('radarWrap').appendChild(f);
  }
});

// ---- status write ----
async function setStatus(d, val) {
  try {
    const r = await fetch(SUPA + '/rest/v1/posts?post_id=eq.' + encodeURIComponent(d.id), {
      method: 'PATCH',
      headers: { 'apikey': ANON, 'Content-Type': 'application/json', 'Prefer': 'return=minimal' },
      body: JSON.stringify({ status: val })
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    d.status = val;
    cacheStatus(d.id, val);
    toast('✓ @' + d.competitor + ' → ' + val, true);
  } catch (e) {
    toast('失败: ' + e.message, false);
  }
  renderWork();
}

// ---- 今日工作 ----
function pillBtn(cls, icon, label) {
  return '<button class="pill ' + cls + '">' + I(icon) + label + '</button>';
}

function renderWork() {
  const pend = DATA.filter(d => d.status === '未处理');
  const shoot = DATA.filter(d => d.status === '拍摄中');
  const done = DATA.filter(d => d.status === '已处理');
  $('stPending').textContent = pend.length;
  $('stShoot').textContent = shoot.length;
  $('stDone').textContent = done.length;

  // shooting queue
  const sl = $('shootList'); sl.innerHTML = '';
  if (!shoot.length) sl.innerHTML = '<div class="none">队列是空的 — Marketer 去爆款雷达挑几条拖进「拍摄中」</div>';
  shoot.forEach(d => {
    const r = document.createElement('div'); r.className = 'row';
    r.innerHTML = '<a class="who2" href="' + esc(d.purl) + '" target="_blank">@' + esc(d.competitor) + '</a>'
      + ((d.x || 0) >= 2 ? '<span class="xb">×' + d.x + '</span>' : '')
      + '<span class="hookline">' + esc(firstLine(d.caption)) + '</span>'
      + '<a class="pill" href="' + esc(d.url) + '" target="_blank">' + I('ext') + '原帖</a>'
      + pillBtn('ok', 'check', '完成') + pillBtn('bad', 'x', '退回');
    const btns = r.querySelectorAll('button');
    btns[0].onclick = () => setStatus(d, '已处理');
    btns[1].onclick = () => setStatus(d, '未处理');
    sl.appendChild(r);
  });

  // picks
  const picks = pend.filter(d => (d.x || 0) >= 2).sort((a, b) => (b.x || 0) - (a.x || 0)).slice(0, 8);
  const pl = $('pickList'); pl.innerHTML = '';
  if (!picks.length) pl.innerHTML = '<div class="none">暂时没有 ×2 以上的未处理爆款 — 等周一自动抓新数据</div>';
  picks.forEach(d => {
    const r = document.createElement('div'); r.className = 'row';
    r.innerHTML = '<span class="xb">×' + d.x + '</span>'
      + '<a class="who2" href="' + esc(d.purl) + '" target="_blank">@' + esc(d.competitor) + '</a>'
      + '<span class="hookline">' + esc(firstLine(d.caption))
      + '<small>🔥' + d.score + ' · ER ' + d.er + '% · 💬' + fmt(d.comments) + '</small></span>'
      + '<a class="pill" href="' + esc(d.url) + '" target="_blank">' + I('ext') + '原帖</a>'
      + pillBtn('ok', 'video', '选中拍摄') + pillBtn('bad', 'x', '跳过');
    const btns = r.querySelectorAll('button');
    btns[0].onclick = () => setStatus(d, '拍摄中');
    btns[1].onclick = () => setStatus(d, '跳过');
    pl.appendChild(r);
  });
  renderMission();
}

function applyStatusCache() {
  try {
    const c = JSON.parse(localStorage.getItem('st_cache') || '{}');
    Object.keys(c).forEach(rid => { const d = byRec[rid]; if (d) d.status = c[rid]; });
  } catch (e) {}
}

function cacheStatus(rid, val) {
  try {
    const c = JSON.parse(localStorage.getItem('st_cache') || '{}');
    c[rid] = val; localStorage.setItem('st_cache', JSON.stringify(c));
  } catch (e) {}
}

// ---- live statuses from Supabase ----
async function refreshStatuses() {
  applyStatusCache(); renderWork();  // last-known statuses first
  if (Date.now() - (+localStorage.getItem('st_ts') || 0) < 600000) return;  // 10-min throttle
  localStorage.setItem('st_ts', String(Date.now()));
  const fresh = {};
  try {
    const r = await fetch(SUPA + '/rest/v1/posts?select=post_id,status', { headers: { 'apikey': ANON } });
    if (!r.ok) return;
    (await r.json()).forEach(row => {
      const d = byRec[row.post_id];
      if (d) d.status = row.status || '未处理';
      if (row.status && row.status !== '未处理') fresh[row.post_id] = row.status;
    });
    localStorage.setItem('st_cache', JSON.stringify(fresh));
    renderWork();
  } catch (e) {}
}

orderSections();
renderMission();
renderWork();
refreshStatuses();
</script>
<script>
(function () {
  var bs = document.querySelectorAll('.theme button');
  function mark() { bs.forEach(function (b) { b.setAttribute('aria-pressed', String(b.getAttribute('data-t') === vrTheme.get())); }); }
  bs.forEach(function (b) { b.addEventListener('click', function () { vrTheme.set(b.getAttribute('data-t')); }); });
  document.addEventListener('themechange', mark);
  mark();
})();
</script>
</body>
</html>
"""


FONTS = """<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Grand+Hotel&family=Quicksand:wght@500;600;700&display=swap" rel="stylesheet">
<link href="https://cdn.jsdelivr.net/npm/lxgw-wenkai-screen-webfont@1.7.0/lxgwwenkaiscreen.css" rel="stylesheet">"""

THEME_CSS = """  /* ===== 少女紫主题(两个页面共用)===== */
  :root {
    color-scheme: light;
    --bg: #f8f4ff; --card: #ffffff; --card-hi: #f3ebff; --border: #e7dbfa; --border-hi: #c9adf3;
    --text: #3b2456; --muted: #6b5589; --faint: #87729f; --accent: #8344d1; --green: #2b8471;
    --orange: #a3479c; --pink: #c03a83; --red: #c4335d; --fire1: #b98af0; --fire2: #f5a3cd; --hot: #c03a83;
    --header-bg: #f3eaff; --inset: #faf6ff; --embed: #f0e8fc;
    --shim-a: #f0e8fc; --shim-b: #faf6ff; --scroll: #d5c0f3; --scroll-hi: #b797e6; --ghost: #c3abe4;
    --cnt-bg: rgba(131,68,209,.09); --shadow: rgba(131,68,209,.16); --overlay: rgba(248,244,255,.93);
    --stripe: rgba(170,122,232,.075); --lace: #e2d0fb; --sel: #e8d9fd; --rose: #fff1f8;
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #1a1126; --card: #251934; --card-hi: #322347; --border: #3d2c56; --border-hi: #5e4585;
    --text: #f3eaff; --muted: #c3b0dd; --faint: #9a87b6; --accent: #cda8f9; --green: #86d8c0;
    --orange: #e6a6e3; --pink: #f9a6cf; --red: #ff92ae; --fire1: #9b6be0; --fire2: #e07fb5; --hot: #f9a6cf;
    --header-bg: #221532; --inset: #1f142d; --embed: #1f142d;
    --shim-a: #1f142d; --shim-b: #2c1e40; --scroll: #4a3569; --scroll-hi: #6a4f94; --ghost: #5e4585;
    --cnt-bg: rgba(205,168,249,.14); --shadow: rgba(0,0,0,.45); --overlay: rgba(20,12,30,.9);
    --stripe: rgba(205,168,249,.06); --lace: #4a3569; --sel: #46306a; --rose: #38203a;
  }
  :root {
    --font: 'Quicksand', 'LXGW WenKai Screen', 'PingFang SC', 'Microsoft YaHei', sans-serif;
    --disp: 'Quicksand', 'LXGW WenKai Screen', 'PingFang SC', sans-serif;
    --script: 'Grand Hotel', 'LXGW WenKai Screen', 'PingFang SC', cursive;
    --bow: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 48'%3E%3Cg fill='%23d6b6fb' stroke='%238344d1' stroke-width='1.8' stroke-linejoin='round'%3E%3Cpath d='M30 21C26 31 21 37 14 41l8 .6 3 5C30 39 32 31 32 22zM34 21c4 10 9 16 16 20l-8 .6-3 5C34 39 32 31 32 22z' fill='%23c79df7'/%3E%3Cpath d='M30 18C21 4 8 1 5 6c-3 6-2 16 3 20 6 4 16 0 22-6zM34 18C43 4 56 1 59 6c3 6 2 16-3 20-6 4-16 0-22-6z'/%3E%3Cpath d='M28 18C21 13 15 12 11 14M36 18c7-5 13-6 17-4' fill='none' stroke-linecap='round'/%3E%3Crect x='26' y='12.500' width='12' height='12' rx='5.500' fill='%23e9d6ff'/%3E%3C/g%3E%3C/svg%3E");
  }
  body { font-size: 14px; font-weight: 500; }
  ::selection { background: var(--sel); }

  /* 顶部:格子布 + 花边 */
  header { backdrop-filter: none; -webkit-backdrop-filter: none; border-bottom: 4px solid var(--lace); padding-bottom: 14px;
    background-color: var(--header-bg);
    background-image: repeating-linear-gradient(90deg, var(--stripe) 0 16px, transparent 16px 32px),
                      repeating-linear-gradient(0deg, var(--stripe) 0 16px, transparent 16px 32px); }
  header::after { content: ''; position: absolute; left: 0; right: 0; top: calc(100% + 3px); height: 9px; pointer-events: none;
    background: radial-gradient(circle at 10px 0, var(--lace) 8.5px, transparent 9px) repeat-x; background-size: 20px 9px; }
  .mark { width: 42px; height: 42px; border-radius: 50%; box-shadow: none; border: 1.5px solid var(--border-hi);
    background: var(--card) var(--bow) center 9px / 30px no-repeat; }
  .mark .ic { display: none; }
  h1 { font-family: var(--script); font-size: 27px; font-weight: 400; letter-spacing: .3px; color: var(--accent); line-height: 1.05; }
  h1 small { font-size: 11.5px; font-weight: 500; color: var(--faint); }

  input#fSearch, select, .btn, .abtn, .num, .theme, .theme button, .me, .pill { border-radius: 999px; }
  select, .btn, input#fSearch { font-size: 13.5px; }
  .btn.on, .chip2.on { border-color: var(--accent); color: var(--accent); background: var(--sel); }

  .plats { gap: 8px; border-bottom: 0; }
  .plat { font: 400 24px/1 var(--script); padding: 7px 14px 9px; border-radius: 14px 14px 0 0; }
  .plat[data-p="xhs"] { font-size: 19px; }
  .plat .cnt { font-size: 12px; font-weight: 700; }
  .plat[data-p="ig"] { --pc: #a93fa6; } .plat[data-p="xhs"] { --pc: #c03a83; } .plat[data-p="fb"] { --pc: #6a57d2; }
  .plat[aria-selected="true"] { color: var(--accent); border-radius: 14px 14px 4px 4px; }

  .tab, .ntab { font-size: 14px; }
  .tab.on, .ntab.on { background: var(--sel); border-color: var(--border-hi); color: var(--text); }
  .tab.on .cnt { background: var(--accent); color: var(--card); }
  .tab.over { background: var(--sel); }
  .chips .lbl, .chip2 { font-size: 13px; }

  /* 卡片:真爆款(自家平均 2 倍以上)才有蝴蝶结 */
  main { margin-top: 38px; }
  .grid { gap: 30px 20px; }
  .card { border-radius: 24px; border-width: 1.5px; overflow: visible; }
  .embed { border-radius: 22px 22px 0 0; overflow: hidden; }
  .card:hover { box-shadow: 0 10px 26px var(--shadow); }
  .card.outlier { border-color: var(--border-hi); }
  .card.outlier::before { top: -21px; left: 50%; right: auto; width: 64px; height: 48px; margin-left: -32px;
    background: var(--bow) center / contain no-repeat; z-index: 3; pointer-events: none; }
  .xgo { border-radius: 999px; background: rgba(59,36,86,.78); }
  .xcover:hover .xgo { background: #8344d1; }
  .who { font-size: 14px; font-weight: 700; }
  .badge { font-size: 11.5px; }
  .badge.bnew, .badge.bhorse, .badge.bbait { background: var(--rose); border-color: var(--border-hi); }
  .num { font-size: 12px; } .num b { font-size: 13px; font-weight: 700; }
  .num.hot, .num.x { border-color: var(--border-hi); }
  .cap { font-size: 14px; line-height: 1.6; } .cap b { font-weight: 700; }
  .ai, .mine { border-left: 0; border-radius: 16px; padding: 11px 14px; font-size: 13.5px; line-height: 1.65; }
  .ai { background: var(--inset); border: 1px dashed var(--border-hi); } .ai b { color: var(--accent); }
  .mine { background: var(--rose); padding-bottom: 0; border-bottom: 11px solid var(--rose); } .mine b { color: var(--pink); }
  .status, .abtn { font-size: 13px; }
  .srow { flex-wrap: wrap; } .status { min-width: 96px; }
  .abtn:hover, .pill:hover { border-color: var(--border-hi); }
  .more button { border-radius: 999px; }
  footer { font-size: 12px; }

  /* 工作台 */
  section, .stat, .obox, #mission, #radarWrap { border-radius: 24px; }
  section h2, .sop h3 { font-size: 16px; } section h2 .ic, .sop h3 .ic, #mission .mt .ic { color: var(--accent); }
  #mission { background: var(--rose); border-color: var(--border-hi); }
  .xb { color: var(--accent); background: var(--inset); border-color: var(--border-hi); }
  .obox button { background: #8344d1; border-radius: 999px; }

  /* 手机:顶部跟着滑走,不挡内容 */
  @media (max-width: 640px) {
    header { position: relative; }
    .plats { gap: 2px; } .plat { padding: 7px 8px 9px; gap: 6px; font-size: 22px; } .plat[data-p="xhs"] { font-size: 17px; }
  }
"""

HTML_TEMPLATE = HTML_TEMPLATE.replace("__FONTS__", FONTS).replace("__THEME__", THEME_CSS)
TEAM_TEMPLATE = TEAM_TEMPLATE.replace("__FONTS__", FONTS).replace("__THEME__", THEME_CSS)


def main():
    svc = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or SUPABASE_ANON_KEY or "").strip()
    if not svc:
        print("ERROR: SUPABASE_SERVICE_ROLE_KEY is not set.")
        sys.exit(1)
    if not SUPABASE_ANON_KEY:
        print("ERROR: SUPABASE_ANON_KEY is not set (needed for browser reads/writes).")
        sys.exit(1)
    if not SUPABASE_URL:
        print("ERROR: SUPABASE_URL is not set.")
        sys.exit(1)

    print("Fetching posts from Supabase...")
    rows = fetch_posts(svc)
    print(f"  {len(rows)} rows")
    posts = [normalize(r) for r in rows]
    posts = [p for p in posts if p]

    # de-dup by post id (keep first)
    seen, unique = set(), []
    for p in posts:
        if p["id"] not in seen:
            seen.add(p["id"])
            unique.append(p)

    # Only accounts still ticked `active` belong on the board. Unticking one in
    # Supabase hides it here; its rows stay in the table, so ticking it back
    # later brings the whole history with it.
    active = fetch_active_handles(svc)
    if active is not None:
        kept = [p for p in unique if _handle(p["competitor"]) in active]
        dropped = sorted({p["competitor"] for p in unique
                          if _handle(p["competitor"]) not in active})
        if kept:
            if dropped:
                print("  hidden (active not ticked): " + ", ".join(dropped))
            print(f"  {len(unique)} -> {len(kept)} posts after the active filter")
            unique = kept
        elif unique:
            print("  WARNING: that would hide every post - skipping the active "
                  "filter. Check the usernames in the competitors table.")

    # 小红书 / Facebook:ID 换成名称再显示(要在 active 过滤之后,过滤是用 ID 比对的)
    if any(p["plat"] != "ig" for p in unique):
        names = fetch_names(svc)
        for p in unique:
            if p["plat"] != "ig":
                fallback = "小红书 " + p["competitor"][-4:] if p["plat"] == "xhs" else p["competitor"]
                p["competitor"] = names.get((p["plat"], p["competitor"]), fallback)

    # outlier multiplier: post score vs the account's own median score
    import statistics
    by_comp = {}
    for p in unique:
        by_comp.setdefault((p["plat"], p["competitor"]), []).append(p["score"] or 0)
    for p in unique:
        scores = [s for s in by_comp[(p["plat"], p["competitor"])] if s > 0]
        med = statistics.median(scores) if len(scores) >= 3 else 0
        p["x"] = round((p["score"] or 0) / med, 1) if med > 0 else 0

    # trending hashtags among outlier posts
    from collections import Counter
    cnt = {"ig": Counter(), "xhs": Counter(), "fb": Counter()}  # 每个平台分开算
    for p in unique:
        if (p.get("x") or 0) >= 2 or (p["score"] or 0) >= 10:
            for tag in re.split(r"[,\s]+", p.get("tags") or ""):
                tag = tag.strip().lstrip("#").lower()
                if len(tag) >= 2:
                    cnt[p["plat"]][tag] += 1
    trends = {k: [[t, n] for t, n in c.most_common(15) if n >= 2][:10] for k, c in cnt.items()}

    myt = timezone(timedelta(hours=8))
    updated = datetime.now(myt).strftime("%Y-%m-%d %H:%M") + " (GMT+8)"
    payload = json.dumps(unique, ensure_ascii=False).replace("</", "<\\/")
    html = (
        HTML_TEMPLATE
        .replace("__BRAND__", BRAND)
        .replace("__SYNC_DAY__", SYNC_DAY)
        .replace("__DATA__", payload)
        .replace("__UPDATED__", updated)
        .replace("__SUPA_URL__", SUPABASE_URL)
        .replace("__SUPA_ANON__", SUPABASE_ANON_KEY)
        .replace("__STATUSES__", json.dumps(STATUSES, ensure_ascii=False))
        .replace("__TRENDS__", json.dumps(trends, ensure_ascii=False))
    )

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"\nWrote {OUT_PATH} with {len(unique)} posts.")

    # team portal — slim payload (no captions beyond first 200 chars needed for hooks)
    team_html = (
        TEAM_TEMPLATE
        .replace("__DATA__", payload)
        .replace("__UPDATED__", updated)
        .replace("__SUPA_URL__", SUPABASE_URL)
        .replace("__SUPA_ANON__", SUPABASE_ANON_KEY)
    )
    team_path = os.path.join(os.path.dirname(OUT_PATH), "team.html")
    with open(team_path, "w", encoding="utf-8") as f:
        f.write(team_html)
    print(f"Wrote {team_path}")


if __name__ == "__main__":
    main()
