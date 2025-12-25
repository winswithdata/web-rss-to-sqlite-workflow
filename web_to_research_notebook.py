# %%
import feedparser
import sqlite3
import requests
from bs4 import BeautifulSoup
import hashlib

import json
import re
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd
import matplotlib.pyplot as plt
from dateutil import parser as date_parser

# %%
out_dir = Path("out")
out_dir.mkdir(exist_ok=True)

db_path = out_dir / "research.db"
notebook_path = out_dir / "notebook.html"
timeline_path = out_dir / "timeline.png"
new_items_csv = out_dir / "new_items.csv"
run_meta_path = out_dir / "run_meta.json"


# %%
# Load config (topic/keywords/feeds live outside the code)
cfg = json.loads(Path("config.json").read_text(encoding="utf-8"))

topic = cfg.get("topic_name", "Topic research")
keywords = cfg.get("keywords", [])
feeds = cfg.get("feeds", [])
max_items_per_feed = int(cfg.get("max_items_per_feed", 50))
notebook_items_limit = int(cfg.get("notebook_items_limit", 120))
fetch_page_meta = bool(cfg.get("fetch_page_meta", True))

if not feeds:
    raise ValueError("config.json needs a non-empty 'feeds' list.")
if not keywords:
    raise ValueError("config.json needs a non-empty 'keywords' list.")

pd.DataFrame(feeds)


# %%
# Small functions for cleaning + dates
def parse_datetime(entry):
    for key in ("published", "updated", "created"):
        val = entry.get(key)
        if val:
            try:
                dt = date_parser.parse(val)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                pass

    for key in ("published_parsed", "updated_parsed"):
        val = entry.get(key)
        if val:
            try:
                return datetime(*val[:6], tzinfo=timezone.utc)
            except Exception:
                pass

    return utc_now()


def utc_now():
    return datetime.now(timezone.utc)


def clean_text(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


# %%
# Dedupe logic: normalize URL + title, then hash to get a stable identifier for each
def normalize_title(title):
    t = clean_text(title).lower()
    t = re.sub(r"[^\w\s]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def standardize_url(url):
    u = clean_text(url)
    if not u:
        return u

    u = u.split("#", 1)[0]

    if "?" in u:
        base, qs = u.split("?", 1)
        keep = []
        for p in qs.split("&"):
            p2 = p.lower()
            if p2.startswith("utm_"):
                continue
            if p2.startswith("fbclid=") or p2.startswith("gclid="):
                continue
            keep.append(p)
        u = base if not keep else base + "?" + "&".join(keep)

    return u


def make_identifier(url, title):
    key = (standardize_url(url) + "||" + normalize_title(title)).encode("utf-8")
    return hashlib.sha256(key).hexdigest()


# %%
# Quick demo : dedupe logic check
demo_url_a = "https://example.com/post?id=1&utm_source=abc"
demo_url_b = "https://example.com/post?id=1"
demo_title_a = "Policy Update!"
demo_title_b = "Policy Update"

pd.DataFrame([{
    "canon_a": standardize_url(demo_url_a),
    "canon_b": standardize_url(demo_url_b),
    "same_fp?": make_identifier(demo_url_a, demo_title_a) == make_identifier(demo_url_b, demo_title_b)
}])


# %%
# Topic match (simple keyword match on title + summary)
def matches_topic(text, keywords_list):
    t = clean_text(text).lower()
    for k in keywords_list:
        k2 = clean_text(k).lower()
        if k2 and k2 in t:
            return True
    return False


# %%
# Open DB and create a small schema (items table enforces dedupe via PRIMARY KEY)
conn = sqlite3.connect(db_path)

conn.execute("""
CREATE TABLE IF NOT EXISTS sources (
    source_name TEXT PRIMARY KEY,
    feed_url TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS items (
    identifier TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    url_canon TEXT NOT NULL,
    published_utc TEXT NOT NULL,
    summary TEXT,
    page_title TEXT,
    page_description TEXT,
    inserted_at_utc TEXT NOT NULL
);
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS runs (
    run_started_utc TEXT PRIMARY KEY,
    topic_name TEXT NOT NULL,
    total_fetched INTEGER NOT NULL,
    total_matched INTEGER NOT NULL,
    total_inserted INTEGER NOT NULL
);
""")

conn.execute("CREATE INDEX IF NOT EXISTS idx_items_published ON items(published_utc);")
conn.execute("CREATE INDEX IF NOT EXISTS idx_items_source ON items(source_name);")
conn.commit()


# %%
# Preview one feed first (to see what data looks like)
first_feed = feeds[0]
parsed = feedparser.parse(first_feed["feed_url"])
entries = getattr(parsed, "entries", [])[:5]

preview = []
for e in entries:
    preview.append({
        "title": clean_text(e.get("title", ""))[:120],
        "link": clean_text(e.get("link", "")) or clean_text(e.get("id", "")),
        "published": str(e.get("published", ""))[:60]
    })

pd.DataFrame(preview)


# %%
# Turn RSS entries into clean item dicts
def scrape_feed(feed_url, source_name, limit):
    d = feedparser.parse(feed_url)
    out = []

    for e in getattr(d, "entries", [])[:limit]:
        title = clean_text(e.get("title", ""))
        url = clean_text(e.get("link", "")) or clean_text(e.get("id", ""))
        summary = clean_text(e.get("summary", ""))[:500]

        if not title or not url:
            continue

        out.append({
            "source_name": source_name,
            "title": title,
            "url": url,
            "published_utc": parse_datetime(e).isoformat(),
            "summary": summary
        })

    return out

items_1 = scrape_feed(first_feed["feed_url"], first_feed["source_name"], limit=10)
pd.DataFrame(items_1).head(3)


# %%
# Filter down to your topic keywords (from title + summary)
def filter_items(items, keywords_list):
    kept = []
    for it in items:
        combined = it["title"] + " " + (it.get("summary") or "")
        if matches_topic(combined, keywords_list):
            kept.append(it)
    return kept

kept_1 = filter_items(items_1, keywords)
pd.DataFrame([{"fetched": len(items_1), "matched_topic": len(kept_1)}])


# %%
# fetch page title/description (some sites block this, keep RSS data)
session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome Safari"
})


def fetch_meta(url, timeout=8):
    try:
        r = session.get(url, timeout=timeout)
        if r.status_code >= 400:
            return None, None

        soup = BeautifulSoup(r.text, "html.parser")

        title = ""
        if soup.title and soup.title.string:
            title = clean_text(soup.title.string)[:200]

        desc = ""
        tag = soup.find("meta", attrs={"name": "description"})
        if tag and tag.get("content"):
            desc = clean_text(tag["content"])[:260]

        if not desc:
            og = soup.find("meta", attrs={"property": "og:description"})
            if og and og.get("content"):
                desc = clean_text(og["content"])[:260]

        return title or None, desc or None
    except Exception:
        return None, None

# %%
# micro demo on one URL (if the site blocks you, you'll just see None values)
if items_1:
    demo_meta = fetch_meta(items_1[0]["url"]) if fetch_page_meta else (None, None)
    pd.DataFrame([{"url": items_1[0]["url"], "page_title": demo_meta[0], "page_desc": demo_meta[1]}])


# %%
# Insert into DB with dedupe enforced (identifier is PRIMARY KEY)
def upsert_source(source_name, feed_url):
    conn.execute("""
    INSERT INTO sources (source_name, feed_url, created_at_utc)
    VALUES (?, ?, ?)
    ON CONFLICT(source_name) DO UPDATE SET feed_url=excluded.feed_url;
    """, (source_name, feed_url, utc_now().isoformat()))
    conn.commit()


def insert_items(items):
    inserted = 0
    new_rows = []

    for it in items:
        fp = make_identifier(it["url"], it["title"])
        url_canon = standardize_url(it["url"])

        page_title, page_desc = (None, None)
        if fetch_page_meta:
            page_title, page_desc = fetch_meta(it["url"])

        try:
            conn.execute("""
            INSERT INTO items (
                identifier, source_name, title, url, url_canon, published_utc,
                summary, page_title, page_description, inserted_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                fp,
                it["source_name"],
                it["title"],
                it["url"],
                url_canon,
                it["published_utc"],
                it.get("summary", ""),
                page_title,
                page_desc,
                utc_now().isoformat()
            ))
            inserted += 1
            new_rows.append({**it, "identifier": fp, "page_title": page_title, "page_description": page_desc})
        except sqlite3.IntegrityError:
            pass

    conn.commit()
    return inserted, pd.DataFrame(new_rows)

# %% for demo
upsert_source(first_feed["source_name"], first_feed["feed_url"])
ins1, df_new1 = insert_items(kept_1)
ins2, _ = insert_items(kept_1)  # run-twice proof

pd.DataFrame([{"first_inserted": ins1, "second_inserted": ins2}])


# %%
# Full run across all feeds (this is the “real workflow” cell)
run_started = utc_now().isoformat()

total_fetched = 0
total_matched = 0
total_inserted = 0
new_frames = []

for f in feeds:
    upsert_source(f["source_name"], f["feed_url"])

    scraped = scrape_feed(f["feed_url"], f["source_name"], limit=max_items_per_feed)
    total_fetched += len(scraped)

    kept = filter_items(scraped, keywords)
    total_matched += len(kept)

    ins, df_new = insert_items(kept)
    total_inserted += ins
    if not df_new.empty:
        new_frames.append(df_new)

df_new_all = pd.concat(new_frames, ignore_index=True) if new_frames else pd.DataFrame()

conn.execute("""
INSERT INTO runs (run_started_utc, topic_name, total_fetched, total_matched, total_inserted)
VALUES (?, ?, ?, ?, ?);
""", (run_started, topic, total_fetched, total_matched, total_inserted))
conn.commit()

run_meta_path.write_text(json.dumps({
    "topic": topic,
    "run_started_utc": run_started,
    "total_fetched": total_fetched,
    "total_matched": total_matched,
    "total_inserted": total_inserted
}, indent=2), encoding="utf-8")

if not df_new_all.empty:
    df_new_all.to_csv(new_items_csv, index=False)

pd.DataFrame([{
    "total_fetched": total_fetched,
    "total_matched": total_matched,
    "new_inserted": total_inserted,
    "new_items_csv_written": bool(new_frames)
}])


# %%
# Query newest items for the notebook view
latest_df = pd.read_sql_query("""
SELECT source_name, title, url, published_utc, summary, page_title, page_description
FROM items
ORDER BY published_utc DESC
LIMIT ?;
""", conn, params=(notebook_items_limit,))

latest_df["published_utc"] = pd.to_datetime(latest_df["published_utc"], utc=True, errors="coerce")
latest_df.head(10)


# %
# Timeline chart: weekly mention counts (simple but research-useful)
timeline_df = pd.read_sql_query("SELECT published_utc FROM items;", conn)
timeline_df["published_utc"] = pd.to_datetime(timeline_df["published_utc"], utc=True, errors="coerce")
timeline_df = timeline_df.dropna(subset=["published_utc"])

if not timeline_df.empty:
    timeline_df["week"] = timeline_df["published_utc"].dt.to_period("W").dt.start_time
    weekly = timeline_df.groupby("week").size().reset_index(name="mentions")

    plt.figure()
    plt.plot(weekly["week"], weekly["mentions"])
    plt.title("Mentions over time (weekly)")
    plt.xlabel("Week")
    plt.ylabel("Count")
    plt.xticks(rotation=35, ha="right")
    plt.tight_layout()
    plt.savefig(timeline_path, dpi=160)
    plt.show()


# %%
# Build notebook.html (simple formatted output you can open/share)
def short_date(dt):
    return "" if pd.isna(dt) else dt.strftime("%Y-%m-%d")


def render_items_html(df):
    blocks = []
    for _, r in df.iterrows():
        summary = clean_text(r.get("summary", ""))[:220]
        page_desc = clean_text(r.get("page_description", "") or "")[:220]

        extra = page_desc if page_desc else summary

        blocks.append(f"""
        <div class="item">
          <div class="title"><a href="{r['url']}" target="_blank" rel="noopener">{clean_text(r['title'])}</a></div>
          <div class="sub">{extra}</div>
          <div class="small">{clean_text(r['source_name'])} · {short_date(r['published_utc'])}</div>
        </div>
        """)
    return "\n".join(blocks)


total_items = conn.execute("SELECT COUNT(*) FROM items;").fetchone()[0]
items_html = render_items_html(latest_df)

timeline_html = f'<img src="{timeline_path.name}" alt="timeline chart">' if timeline_path.exists() else "<p>No timeline yet.</p>"

html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{topic}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin:0; background:#f7f7f7; color:#222; }}
    .page {{ max-width:1100px; margin:0 auto; padding:2rem 1.5rem 3rem; background:#fff; }}
    h1 {{ margin:0; font-size:1.9rem; }}
    .meta {{ margin-top:0.5rem; color:#666; }}
    .grid {{ display:grid; grid-template-columns:1.2fr 0.8fr; gap:1.2rem; margin-top:1.5rem; }}
    .card {{ border:1px solid #eee; border-radius:10px; padding:1rem; background:#fafafa; }}
    .item {{ padding:0.9rem 0; border-bottom:1px solid #eee; }}
    .item:last-child {{ border-bottom:0; }}
    .title a {{ color:#1a0dab; text-decoration:none; font-weight:600; }}
    .sub {{ margin-top:0.3rem; color:#555; font-size:0.9rem; }}
    .small {{ color:#777; font-size:0.85rem; margin-top:0.25rem; }}
    img {{ max-width:100%; border:1px solid #eee; border-radius:10px; background:#fff; }}
  </style>
</head>
<body>
  <div class="page">
    <h1>{topic}</h1>
    <div class="meta">
      Last run: <strong>{run_started}</strong> · Total stored: <strong>{total_items}</strong> · New this run: <strong>{total_inserted}</strong>
    </div>

    <div class="grid">
      <div class="card">
        <h2 style="margin-top:0;">Latest items</h2>
        {items_html}
      </div>

      <div class="card">
        <h2 style="margin-top:0;">Timeline</h2>
        {timeline_html}
        <div class="meta" style="margin-top:0.8rem;">
          Exports: {new_items_csv.name if new_items_csv.exists() else "no new_items.csv this run"}
        </div>
      </div>
    </div>
  </div>
</body>
</html>
"""

notebook_path.write_text(html, encoding="utf-8")
notebook_path


# %%
# Close DB (prevents locked-file headaches on Windows)

conn.close()

# %% final demo
conn = sqlite3.connect(db_path)
# view the whole table
pd.read_sql_query("SELECT * FROM items;", conn).head(5)
# conn.close()

# %%
