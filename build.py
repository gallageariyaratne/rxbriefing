"""
RxBriefing build script.

What this does, in order:
  1. Loads the ticker list from tickers.csv
  2. Pulls news from Finnhub (if FINNHUB_API_KEY is set) and from free RSS feeds
  3. Keeps only stories that mention one of our tickers / companies
  4. Tags each story (FDA, Clinical, M&A, Earnings, ...)
  5. Fetches today's % price change for each ticker that appears
  6. Merges with the stories we already saved (data/news.json), keeps the last
     10 days on the homepage, and archives every story forever by month in
     data/archive/YYYY-MM.json (served at /archive/)
  7. Writes site/data/news.json + feed.xml + daily.xml + sitemap.xml

Run it with:  python build.py
"""

import csv
import hashlib
import html
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import feedparser
import requests

ROOT = Path(__file__).parent
SITE = ROOT / "site"
DATA_FILE = ROOT / "data" / "news.json"
ARCHIVE_DIR = ROOT / "data" / "archive"          # permanent monthly archive (committed)
SITE_ARCHIVE_DIR = SITE / "data" / "archive"     # copy deployed to Cloudflare
SITE_URL = os.environ.get("SITE_URL", "https://rxbriefing.com")
SITE_NAME = "RxBriefing"
FINNHUB_KEY = os.environ.get("FINNHUB_API_KEY", "").strip()
KEEP_DAYS = 10

# Daily email digest window (see write_daily_feed). Times are US Eastern.
DIGEST_SEND_HOUR = 7      # the email goes out at 7:00 AM ET
DIGEST_LEAD_HOURS = 2     # cutoff is 2 h before send; window covers the previous 24 h
MAX_SUMMARY = 240

# Free RSS feeds. Add or remove lines freely.
RSS_FEEDS = [
    ("FDA", "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml"),
    ("GlobeNewswire", "https://www.globenewswire.com/RssFeed/subjectcode/13-Health/feedTitle/GlobeNewswire%20-%20Health"),
    ("PR Newswire", "https://www.prnewswire.com/rss/health-latest-news/health-latest-news-list.rss"),
    ("Fierce Biotech", "https://www.fiercebiotech.com/rss/xml"),
    ("Fierce Pharma", "https://www.fiercepharma.com/rss/xml"),
    ("Fierce Healthcare", "https://www.fiercehealthcare.com/rss/xml"),
    ("BioPharma Dive", "https://www.biopharmadive.com/feeds/news/"),
    ("MedTech Dive", "https://www.medtechdive.com/feeds/news/"),
    ("Healthcare Dive", "https://www.healthcaredive.com/feeds/news/"),
    ("STAT", "https://www.statnews.com/feed/"),
    ("Endpoints", "https://endpts.com/feed/"),
]

# Event tags. Order matters: the first rule that matches wins.
TAG_RULES = [
    ("FDA", r"\bfda\b|\bapprov(es|ed|al)\b|\bpdufa\b|complete response letter|\bcrl\b|breakthrough (therapy|designation)|priority review|fast track|orphan drug|\bnda\b|\bbla\b|\bema\b|\bchmp\b|510\(k\)|\bde novo\b|fda clearance|accelerated approval"),
    ("M&A", r"\bacquir(e|es|ed|ing)\b|\bacquisition\b|\bmerger\b|\bbuyout\b|\btakeover\b|\bto buy\b|agrees to be acquired|all-cash deal|\bbid for\b|takes? stake"),
    ("GLP-1", r"glp-1|glp1|\bobesity\b|weight[- ]loss|semaglutide|tirzepatide|zepbound|wegovy|ozempic|mounjaro|orforglipron|retatrutide|cagrisema"),
    ("Clinical", r"\bphase (1|2|3|i|ii|iii)\b|clinical trial|\btrial (data|results|readout)|\breadout\b|\btopline\b|top-line|primary endpoint|\bplacebo\b|\bpivotal\b|interim (data|analysis)|\bdosed\b|first patient"),
    ("Earnings", r"\bearnings\b|\bq[1-4]\b|quarterly (results|revenue|profit)|\brevenue\b|\beps\b|(raises|cuts|lowers|reaffirms|boosts) (guidance|outlook|forecast)|\bbeats\b|\bmisses\b|full-year|fiscal (year|quarter)"),
    ("Analyst", r"\bupgrade[sd]?\b|\bdowngrade[sd]?\b|initiates coverage|price target|\boverweight\b|\bunderweight\b|\boutperform\b|\bunderperform\b|(buy|sell|hold) rating|analyst"),
    ("Legal", r"\blawsuit\b|\bsues?\b|\bsettle(s|d|ment)\b|\blitigation\b|\bpatent\b|\bcourt\b|\binjunction\b|\bverdict\b|\bdoj\b|\bftc\b|antitrust|\bprobe\b|\bfine[sd]?\b"),
    ("Policy", r"\bmedicare\b|\bmedicaid\b|\bcms\b|\bhhs\b|\btariff|drug pric|most favored nation|\bira\b|\bcongress\b|\bsenate\b|senators?\b|star rating|\brfk\b|kennedy|executive order|\b340b\b|regulator"),
    ("Financing", r"public offering|\bnotes due\b|secured notes|\bconvertible\b|\bipo\b|at-the-market|\bprices? \$|raises \$|\bbanks \$|\bfinancing\b|credit facility|\bseries [a-d]\b|venture|funding round"),
    ("Health AI", r"\bai\b|\bai-|artificial intelligence|machine learning|\balgorithm|\bllm\b|\bgenerative\b|foundation model|\bagentic\b|\bcopilot\b"),
]

SECTOR_LABELS = {
    "pharma": "Pharma", "biotech": "Biotech", "medtech": "Medtech", "tools": "Tools & Dx",
    "payers": "Payers & Providers", "pharmacy": "Pharmacy & Dist.", "healthit": "Health IT",
    "healthai": "Health AI", "etf": "ETFs",
}


# ---------------------------------------------------------------- helpers
def load_tickers():
    out = {}
    with open(ROOT / "tickers.csv", newline="") as f:
        for row in csv.DictReader(f):
            row["ticker"] = row["ticker"].strip().upper()
            row["aliases"] = [a.strip().lower() for a in row["match"].split("|") if a.strip()]
            out[row["ticker"]] = row
    return out


def clean(text, limit=None):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0] + "…"
    return text


def parse_date(e):
    """RSS feeds disagree on where the date lives; try everything, fall back to now."""
    from email.utils import parsedate_to_datetime
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        when = e.get(key)
        if when:
            return datetime(*when[:6], tzinfo=timezone.utc).isoformat()
    for key in ("published", "updated", "dc_date", "date", "pubDate"):
        raw = e.get(key)
        if raw:
            try:
                d = parsedate_to_datetime(raw)
            except Exception:
                try:
                    d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except Exception:
                    continue
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d.astimezone(timezone.utc).isoformat()
    return datetime.now(timezone.utc).isoformat()


def story_id(url, headline):
    return hashlib.sha1((url or headline).encode()).hexdigest()[:12]


def match_tickers(text, tickers):
    """Find tickers whose company name/alias appears in the text."""
    t = " " + text.lower() + " "
    found = []
    for sym, row in tickers.items():
        for alias in row["aliases"]:
            # whole-word match so 'hims' doesn't match 'whims'
            if re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", t):
                found.append(sym)
                break
    return found


def tag(headline, summary):
    text = (headline + " " + summary).lower()
    for name, pattern in TAG_RULES:
        if re.search(pattern, text):
            return name
    return "News"


def finnhub(path, **params):
    params["token"] = FINNHUB_KEY
    r = requests.get("https://finnhub.io/api/v1" + path, params=params, timeout=20)
    if r.status_code == 429:  # rate limited, wait and retry once
        time.sleep(20)
        r = requests.get("https://finnhub.io/api/v1" + path, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- fetchers
def fetch_finnhub_news(tickers):
    if not FINNHUB_KEY:
        print("FINNHUB_API_KEY not set — skipping Finnhub news")
        return []
    stories = []
    today = datetime.now(timezone.utc).date()
    frm, to = (today - timedelta(days=2)).isoformat(), today.isoformat()
    # Speed-up: each run queries a rotating slice of the list so a run stays
    # under ~3 minutes on the free tier. Every ticker gets checked at least
    # once per hour (4 runs x 15 min).
    syms = [s for s in tickers if tickers[s]["sector"] != "etf"]
    slot = (datetime.now(timezone.utc).minute // 15) % 4
    batch = [s for i, s in enumerate(syms) if i % 4 == slot]
    print(f"Finnhub: checking {len(batch)} of {len(syms)} tickers (slice {slot+1}/4)")
    for sym in batch:
        try:
            for a in finnhub("/company-news", symbol=sym, **{"from": frm, "to": to}):
                stories.append({
                    "id": story_id(a.get("url"), a.get("headline")),
                    "headline": clean(a.get("headline")),
                    "summary": clean(a.get("summary"), MAX_SUMMARY),
                    "url": a.get("url"),
                    "source": a.get("source") or "Finnhub",
                    "published": datetime.fromtimestamp(a.get("datetime", 0), timezone.utc).isoformat(),
                    "tickers": [sym],
                })
        except Exception as e:
            print(f"  finnhub {sym}: {e}")
        time.sleep(1.05)  # free tier allows 60 calls/minute
    print(f"Finnhub: {len(stories)} stories")
    return stories


def fetch_rss(tickers):
    stories = []
    for source, url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url, request_headers={"User-Agent": "RxBriefing/1.0"})
            for e in feed.entries:
                headline = clean(e.get("title"))
                summary = clean(e.get("summary") or e.get("description"), MAX_SUMMARY)
                published = parse_date(e)
                stories.append({
                    "id": story_id(e.get("link"), headline),
                    "headline": headline,
                    "summary": summary,
                    "url": e.get("link"),
                    "source": source,
                    "published": published,
                    "tickers": match_tickers(headline + " " + summary, tickers),
                })
        except Exception as ex:
            print(f"  rss {source}: {ex}")
    print(f"RSS: {len(stories)} stories")
    return stories


def fetch_quotes(symbols):
    quotes = {}
    if not FINNHUB_KEY:
        return quotes
    for sym in symbols:
        try:
            q = finnhub("/quote", symbol=sym)
            if q.get("c"):
                quotes[sym] = {"price": round(q["c"], 2), "change_pct": round(q.get("dp") or 0, 2)}
        except Exception as e:
            print(f"  quote {sym}: {e}")
        time.sleep(1.05)
    print(f"Quotes: {len(quotes)}")
    return quotes


# ---------------------------------------------------------------- archive
def update_archive(stories):
    """Archive every story forever, one JSON file per month.

    The homepage keeps only KEEP_DAYS, but nothing is ever deleted here:
    stories are merged into data/archive/YYYY-MM.json (committed back to the
    repo by the workflow) and copied to site/data/archive/ for /archive/.
    """
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    SITE_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    by_month = {}
    for s in stories:
        if s.get("id") and s.get("published"):
            by_month.setdefault(s["published"][:7], {})[s["id"]] = s

    months = []
    for path in sorted(ARCHIVE_DIR.glob("????-??.json")):
        month = path.stem
        try:
            existing = {s["id"]: s for s in json.loads(path.read_text()).get("stories", [])}
        except (json.JSONDecodeError, KeyError, TypeError):
            existing = {}
        for sid, s in by_month.pop(month, {}).items():
            if sid in existing:
                old = existing[sid]
                old["tickers"] = sorted(set(old.get("tickers", [])) | set(s.get("tickers", [])))
                if s["published"] < old["published"]:
                    old["published"] = s["published"]
            else:
                existing[sid] = s
        rows = sorted(existing.values(), key=lambda s: s["published"], reverse=True)
        text = json.dumps({"month": month, "stories": rows}, separators=(",", ":"))
        path.write_text(text)
        (SITE_ARCHIVE_DIR / path.name).write_text(text)
        months.append({"month": month, "count": len(rows),
                       "oldest": rows[-1]["published"] if rows else None,
                       "newest": rows[0]["published"] if rows else None})

    for month, fresh in sorted(by_month.items()):   # a month with no file yet
        rows = sorted(fresh.values(), key=lambda s: s["published"], reverse=True)
        text = json.dumps({"month": month, "stories": rows}, separators=(",", ":"))
        (ARCHIVE_DIR / f"{month}.json").write_text(text)
        (SITE_ARCHIVE_DIR / f"{month}.json").write_text(text)
        months.append({"month": month, "count": len(rows),
                       "oldest": rows[-1]["published"], "newest": rows[0]["published"]})

    months.sort(key=lambda m: m["month"], reverse=True)
    index = {"updated": datetime.now(timezone.utc).isoformat(),
             "total": sum(m["count"] for m in months), "months": months}
    (SITE_ARCHIVE_DIR / "index.json").write_text(json.dumps(index))
    print(f"Archive: {index['total']} stories in {len(months)} months")
    return index


# ---------------------------------------------------------------- main
def main():
    tickers = load_tickers()
    SITE.mkdir(exist_ok=True)
    (SITE / "data").mkdir(exist_ok=True)
    DATA_FILE.parent.mkdir(exist_ok=True)

    old = {}
    if DATA_FILE.exists():
        old = {s["id"]: s for s in json.loads(DATA_FILE.read_text()).get("stories", [])}

    fresh = fetch_rss(tickers) + fetch_finnhub_news(tickers)

    # Keep only health-relevant stories: those matched to a ticker, or from a
    # health-only source (FDA / Fierce / Dive / STAT / Endpoints) — those are
    # relevant even without a ticker.
    health_sources = {"FDA", "Fierce Biotech", "Fierce Pharma", "Fierce Healthcare",
                      "BioPharma Dive", "MedTech Dive", "Healthcare Dive", "STAT", "Endpoints"}
    merged = dict(old)
    for s in fresh:
        if not s["headline"] or not s["url"]:
            continue
        if not s["tickers"] and s["source"] not in health_sources:
            continue
        if s["id"] in merged:
            old_s = merged[s["id"]]
            old_s["tickers"] = sorted(set(old_s["tickers"]) | set(s["tickers"]))
            if s["published"] < old_s["published"]:   # a real date replaced a fetch-time stamp
                old_s["published"] = s["published"]
            continue
        s["tag"] = tag(s["headline"], s["summary"])
        s["sectors"] = sorted({tickers[t]["sector"] for t in s["tickers"] if t in tickers})
        merged[s["id"]] = s

    # Archive everything before the homepage window drops the older stories.
    update_archive(list(merged.values()))

    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    stories = sorted((s for s in merged.values() if s["published"] >= cutoff),
                     key=lambda s: s["published"], reverse=True)

    # Quotes only for tickers seen in the last 24h (keeps API calls low)
    recent_cut = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    recent_syms = sorted({t for s in stories if s["published"] >= recent_cut for t in s["tickers"]})
    quotes = fetch_quotes(recent_syms[:80])

    payload = {
        "site": SITE_NAME,
        "updated": datetime.now(timezone.utc).isoformat(),
        "quotes": quotes,
        "tickers": {k: {"name": v["name"], "sector": v["sector"]} for k, v in tickers.items()},
        "sector_labels": SECTOR_LABELS,
        "stories": stories,
    }
    DATA_FILE.write_text(json.dumps(payload, indent=1))
    (SITE / "data" / "news.json").write_text(json.dumps(payload))
    write_feed(stories)
    write_daily_feed(stories, quotes)
    write_briefing(stories, quotes, tickers)
    write_sitemap()
    print(f"Done: {len(stories)} stories kept")


def write_feed(stories):
    items = "".join(
        f"<item><title>{html.escape(s['headline'])}</title><link>{html.escape(s['url'])}</link>"
        f"<guid>{s['id']}</guid><pubDate>{datetime.fromisoformat(s['published']).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>"
        f"<description>{html.escape(s['summary'])}</description></item>"
        for s in stories[:50])
    (SITE / "feed.xml").write_text(
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>{SITE_NAME}</title>'
        f'<link>{SITE_URL}</link><description>Pharma, biotech, medtech and health AI stock news</description>{items}</channel></rss>')


def write_daily_feed(stories, quotes):
    """Builds site/daily.xml: only stories inside the digest window.

    Window = [cutoff - 24h, cutoff], where cutoff = today's send time minus
    DIGEST_LEAD_HOURS. Before the cutoff on a given day the window still
    points at the previous day, so whenever the email tool fetches the feed
    in the morning it gets exactly 'yesterday'.
    """
    et = ZoneInfo("America/New_York")
    now = datetime.now(et)
    cutoff = now.replace(hour=DIGEST_SEND_HOUR - DIGEST_LEAD_HOURS, minute=0, second=0, microsecond=0)
    if now < cutoff:
        cutoff -= timedelta(days=1)
    start = cutoff - timedelta(days=1)
    s_iso, c_iso = start.astimezone(timezone.utc).isoformat(), cutoff.astimezone(timezone.utc).isoformat()
    picked = [s for s in stories if s_iso <= s["published"] < c_iso]

    # Order: tagged events first (FDA, M&A, Clinical...) then the rest; cap at 40.
    priority = {"FDA": 0, "M&A": 1, "Clinical": 2, "GLP-1": 3, "Earnings": 4, "Policy": 5,
                "Analyst": 6, "Health AI": 7, "Financing": 8, "Legal": 9, "News": 10}
    picked.sort(key=lambda s: (priority.get(s["tag"], 10), s["published"]), reverse=False)
    picked = picked[:40]

    day_label = start.strftime("%A, %B %d, %Y")
    movers = sorted(((k, v["change_pct"]) for k, v in quotes.items()), key=lambda kv: -abs(kv[1]))[:8]
    movers_txt = "  ·  ".join(f"{k} {v:+.2f}%" for k, v in movers)
    items = "".join(
        f"<item><title>[{html.escape(s['tag'])}] {html.escape(s['headline'])}</title><link>{html.escape(s['url'])}</link>"
        f"<guid>{s['id']}</guid><pubDate>{datetime.fromisoformat(s['published']).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>"
        f"<description>{html.escape(', '.join(s['tickers']) + ' — ' if s['tickers'] else '')}{html.escape(s['summary'] or s['source'])}</description></item>"
        for s in picked)
    (SITE / "daily.xml").write_text(
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>{SITE_NAME} Daily — {day_label}</title>'
        f'<link>{SITE_URL}</link><description>Movers: {html.escape(movers_txt)}. {len(picked)} healthcare stories from the last trading day.</description>{items}</channel></rss>')
    print(f"Daily digest: {len(picked)} stories ({start:%m/%d %I%p} → {cutoff:%m/%d %I%p} ET)")


def write_sitemap():
    urls = [f"<url><loc>{SITE_URL}/</loc><changefreq>hourly</changefreq></url>",
            f"<url><loc>{SITE_URL}/archive/</loc><changefreq>daily</changefreq></url>",
            f"<url><loc>{SITE_URL}/briefing/</loc><changefreq>daily</changefreq></url>",
            f"<url><loc>{SITE_URL}/pipeline/</loc><changefreq>monthly</changefreq></url>",
            f"<url><loc>{SITE_URL}/about/</loc><changefreq>monthly</changefreq></url>",
            f"<url><loc>{SITE_URL}/privacy/</loc><changefreq>monthly</changefreq></url>",
            f"<url><loc>{SITE_URL}/contact/</loc><changefreq>monthly</changefreq></url>"]
    for d in sorted((SITE / "briefing").glob("*/index.html")) if (SITE / "briefing").exists() else []:
        urls.append(f"<url><loc>{SITE_URL}/briefing/{d.parent.name}/</loc><changefreq>weekly</changefreq></url>")
    for d in sorted((SITE / "company").glob("*/index.html")) if (SITE / "company").exists() else []:
        urls.append(f"<url><loc>{SITE_URL}/company/{d.parent.name}/</loc><changefreq>daily</changefreq></url>")
    (SITE / "sitemap.xml").write_text(
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(urls) + "</urlset>")
    (SITE / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n")




# ---------------------------------------------------------------- briefing
# Original daily analysis, generated from our own story data: counts, mix,
# most-covered companies and price movers, with the day's notable items
# linked to their sources. This is RxBriefing's own editorial layer on top
# of the wire, regenerated every run for the last 14 days from the story
# window, so dated pages stay stable without extra storage.

BRIEFING_DAYS = 14
TAG_PHRASES = {
    "FDA": "regulatory decisions and FDA actions",
    "Clinical": "clinical trial readouts",
    "M&A": "mergers, acquisitions and licensing deals",
    "Earnings": "earnings and guidance",
    "Analyst": "analyst rating changes",
    "GLP-1": "GLP-1 and obesity-drug news",
    "Policy": "health policy and pricing",
    "Legal": "legal and patent disputes",
    "Financing": "financings and offerings",
    "Health AI": "health AI announcements",
    "News": "general company news",
}

def _briefing_stats(day_stories, all_stories):
    from collections import Counter
    tags = Counter(s["tag"] for s in day_stories)
    tickers_c = Counter(t for s in day_stories for t in s["tickers"])
    sectors = Counter(sec for s in day_stories for sec in s["sectors"])
    sources = Counter(s["source"] for s in day_stories)
    base_tags = Counter(s["tag"] for s in all_stories)
    base_total = max(len(all_stories), 1)
    return tags, tickers_c, sectors, sources, base_tags, base_total

def _stories(n):
    return f"{n} story" if n == 1 else f"{n} stories"

def _pct(n, total):
    return f"{100 * n / total:.0f}%" if total else "0%"

def write_briefing(stories, quotes, tickers):
    et = ZoneInfo("America/New_York")
    today = datetime.now(et).date()
    out_dir = SITE / "briefing"
    out_dir.mkdir(exist_ok=True)
    pages = []
    for offset in range(BRIEFING_DAYS):
        day = today - timedelta(days=offset)
        day_stories = [s for s in stories
                       if datetime.fromisoformat(s["published"]).astimezone(et).date() == day]
        if len(day_stories) < 5:
            continue
        pages.append((day, day_stories))
    for i, (day, day_stories) in enumerate(pages):
        prev_day = pages[i + 1][0] if i + 1 < len(pages) else None
        next_day = pages[i - 1][0] if i > 0 else None
        page_html = _briefing_page(day, day_stories, stories, quotes if i == 0 else {},
                                   tickers, prev_day, next_day, is_latest=(i == 0))
        dated = out_dir / day.isoformat()
        dated.mkdir(exist_ok=True)
        (dated / "index.html").write_text(page_html)
        if i == 0:
            (out_dir / "index.html").write_text(page_html)
    full = [(d, ds) for d, ds in pages if len(ds) >= 30]
    if pages and len(pages[0][1]) < 30 and full:
        d, ds = full[0]
        idx = pages.index((d, ds))
        prev_day = pages[idx + 1][0] if idx + 1 < len(pages) else None
        (out_dir / "index.html").write_text(
            _briefing_page(d, ds, stories, quotes, tickers, prev_day, pages[idx - 1][0] if idx else None, True))
    print(f"Briefing: {len(pages)} daily pages")

def _briefing_page(day, day_stories, all_stories, quotes, tickers, prev_day, next_day, is_latest):
    tags, tickers_c, sectors, sources, base_tags, base_total = _briefing_stats(day_stories, all_stories)
    total = len(day_stories)
    day_label = day.strftime("%A, %B %d, %Y")
    top_tag, top_tag_n = tags.most_common(1)[0]
    ranked_tags = [(t, n) for t, n in tags.most_common() if t != "News"]
    lead_tag, lead_n = ranked_tags[0] if ranked_tags else (top_tag, top_tag_n)
    second = ranked_tags[1] if len(ranked_tags) > 1 else None
    top_tickers = tickers_c.most_common(8)
    top_sectors = sectors.most_common(4)
    fda = [s for s in day_stories if s["tag"] == "FDA"][:5]
    clinical = [s for s in day_stories if s["tag"] == "Clinical"][:5]
    deals = [s for s in day_stories if s["tag"] in ("M&A", "Financing")][:5]
    movers = sorted(((k, v["change_pct"]) for k, v in quotes.items() if v.get("change_pct") is not None),
                    key=lambda kv: -abs(kv[1]))[:8]

    def name(t):
        return tickers.get(t, {}).get("name", t)

    lead = (f"RxBriefing tracked {total} healthcare stories on {day_label}, drawn from "
            f"{len(sources)} sources. The day's centre of gravity was "
            f"{TAG_PHRASES.get(lead_tag, lead_tag.lower())}, with {_stories(lead_n)} "
            f"({_pct(lead_n, total)} of the wire)")
    if second:
        lead += (f", followed by {TAG_PHRASES.get(second[0], second[0].lower())} "
                 f"at {_stories(second[1])}")
    lead += "."

    base_share = 100 * base_tags.get(lead_tag, 0) / base_total
    day_share = 100 * lead_n / total
    if day_share >= base_share + 3:
        mix_note = (f"That is a heavier {lead_tag} day than usual: {lead_tag} stories are "
                    f"{day_share:.0f}% of today's wire against {base_share:.0f}% across the "
                    f"last {KEEP_DAYS} days, which usually means a cluster of scheduled "
                    f"events landing together rather than one company dominating.")
    elif day_share <= base_share - 3:
        mix_note = (f"That is a lighter {lead_tag} share than the recent run rate "
                    f"({day_share:.0f}% today against {base_share:.0f}% over {KEEP_DAYS} days), "
                    f"so the day's news was spread across topics rather than driven by one theme.")
    else:
        mix_note = (f"The mix is close to the recent run rate, with {lead_tag} at "
                    f"{day_share:.0f}% of the wire against {base_share:.0f}% over the last "
                    f"{KEEP_DAYS} days. No single theme ran away with the day.")

    if top_tickers:
        t0, n0 = top_tickers[0]
        coverage = (f"{name(t0)} ({t0}) was the most covered company on the wire with {_stories(n0)}")
        if len(top_tickers) > 1:
            t1, n1 = top_tickers[1]
            coverage += f", ahead of {name(t1)} ({t1}) at {n1}"
        coverage += (". Heavy coverage usually tracks a live catalyst, an earnings print, a "
                     "regulatory date or an analyst cycle, so the company pages linked below "
                     "are the fastest way to see what is driving each name.")
    else:
        coverage = "No single company dominated coverage today."

    if top_sectors:
        s0, sn0 = top_sectors[0]
        sector_note = (f"By sector, {SECTOR_LABELS.get(s0, s0)} produced the most news "
                       f"({sn0} tagged stories)")
        if len(top_sectors) > 1:
            s1, sn1 = top_sectors[1]
            sector_note += f", with {SECTOR_LABELS.get(s1, s1)} next at {sn1}"
        sector_note += ". Sector counts overlap, since one story can sit in two sectors."
    else:
        sector_note = ""

    def story_list(items):
        if not items:
            return "<p>Nothing material in this category today.</p>"
        lis = "".join(
            f'<li><a href="{html.escape(s["url"])}" rel="noopener">{html.escape(s["headline"])}</a>'
            f' <span class="src">{html.escape(s["source"])}{" · " + ", ".join(s["tickers"]) if s["tickers"] else ""}</span></li>'
            for s in items)
        return f"<ul class='items'>{lis}</ul>"

    tag_rows = "".join(
        f"<tr><td>{html.escape(t)}</td><td>{n}</td><td>{_pct(n, total)}</td></tr>"
        for t, n in tags.most_common())
    ticker_rows = "".join(
        f'<tr><td><a href="/company/{t.lower()}/">{t}</a></td><td>{html.escape(name(t))}</td><td>{n}</td></tr>'
        for t, n in top_tickers)
    mover_rows = "".join(
        f'<tr><td><a href="/company/{k.lower()}/">{k}</a></td><td>{html.escape(name(k))}</td>'
        f'<td class="{"up" if v >= 0 else "down"}">{v:+.2f}%</td></tr>'
        for k, v in movers)
    movers_block = (f"<h2>Biggest price moves among covered names</h2>"
                    f"<p>Delayed prices for companies in today's news, ranked by the size of the move. "
                    f"A big move on heavy coverage usually marks the day's real catalyst.</p>"
                    f"<table><tr><th>Ticker</th><th>Company</th><th>Change</th></tr>{mover_rows}</table>"
                    if movers else "")

    nav_prev = f'<a href="/briefing/{prev_day.isoformat()}/">Previous day</a>' if prev_day else ""
    nav_next = f'<a href="/briefing/{next_day.isoformat()}/">Next day</a>' if next_day else ""
    canonical = f"{SITE_URL}/briefing/" if is_latest else f"{SITE_URL}/briefing/{day.isoformat()}/"
    title = f"Daily Briefing, {day_label} - RxBriefing"
    desc = (f"RxBriefing's own analysis of {day_label}: {total} healthcare stories, "
            f"led by {TAG_PHRASES.get(lead_tag, lead_tag.lower())}, with the most covered "
            f"companies, sector mix and notable FDA, clinical and deal news.")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta name="google-adsense-account" content="ca-pub-9469327083408350">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(desc)}">
<link rel="canonical" href="{canonical}">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><rect width='32' height='32' fill='%23141414'/><text x='16' y='23' font-size='18' text-anchor='middle' fill='white' font-family='Georgia,serif' font-weight='700'>Rx</text></svg>">
<style>
  :root {{ --paper:#FAF9F6; --paper2:#F1EFE9; --ink:#141414; --ink2:#3A3A38; --mute:#6B6B66; --rule:#D9D6CF; --rule2:#EAE7E0;
    --red:#B42318; --green:#137A3A; box-sizing:border-box; padding-top:env(safe-area-inset-top,0px); padding-bottom:env(safe-area-inset-bottom,0px); }}
  :root[data-theme="dark"] {{ --paper:#121212; --paper2:#1B1B1B; --ink:#EDEBE6; --ink2:#CFCCC4; --mute:#9A978F; --rule:#2E2E2C; --rule2:#232321; --red:#E5604F; --green:#4CC77A; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--paper); color:var(--ink); font-family:Arial,Helvetica,sans-serif; font-size:15px; line-height:1.55; -webkit-font-smoothing:antialiased; }}
  a {{ color:inherit; text-decoration:underline; text-underline-offset:2px; }}
  .wrap {{ max-width:820px; margin:0 auto; padding:0 18px; }}
  .dateline {{ display:flex; justify-content:space-between; align-items:center; font-size:12px; color:var(--mute); padding:8px 0; border-bottom:1px solid var(--rule); }}
  .dateline button {{ background:none; border:0; padding:0; color:var(--mute); cursor:pointer; text-decoration:underline; text-underline-offset:2px; font:inherit; }}
  .mast {{ padding:16px 0 12px; }}
  .logo {{ display:flex; align-items:center; gap:12px; text-decoration:none; }}
  .logo .mark {{ width:44px; height:44px; background:var(--ink); color:var(--paper); display:grid; place-items:center; font-weight:700; font-size:22px; letter-spacing:-.03em; }}
  .logo .name {{ font-weight:700; font-size:34px; letter-spacing:-.02em; line-height:1; }}
  .logo .sub {{ font-size:12px; color:var(--mute); margin-top:4px; }}
  nav.sections {{ border-top:2px solid var(--ink); border-bottom:1px solid var(--rule); }}
  nav.sections ul {{ list-style:none; margin:0; padding:0; display:flex; gap:22px; overflow-x:auto; scrollbar-width:none; font-size:13px; font-weight:600; letter-spacing:.02em; text-transform:uppercase; }}
  nav.sections a {{ display:block; padding:10px 0; white-space:nowrap; text-decoration:none; }}
  h1 {{ font-size:clamp(24px,3vw,32px); line-height:1.15; letter-spacing:-.01em; margin:22px 0 6px; }}
  h2 {{ font-size:18px; margin:24px 0 6px; }}
  p, li {{ color:var(--ink2); }}
  .lede {{ font-size:16px; }}
  .byline {{ font-size:13px; color:var(--mute); margin:0 0 14px; }}
  table {{ border-collapse:collapse; width:100%; margin:8px 0 4px; font-size:14px; }}
  th, td {{ text-align:left; padding:6px 10px 6px 0; border-bottom:1px solid var(--rule2); }}
  th {{ color:var(--mute); font-weight:600; font-size:12px; text-transform:uppercase; letter-spacing:.04em; }}
  .up {{ color:var(--green); }} .down {{ color:var(--red); }}
  ul.items {{ padding-left:18px; }} ul.items li {{ margin:6px 0; }}
  .src {{ color:var(--mute); font-size:13px; }}
  .daynav {{ display:flex; justify-content:space-between; margin:26px 0 0; font-size:14px; }}
  footer {{ border-top:1px solid var(--rule); padding:16px 0 30px; color:var(--mute); font-size:12px; line-height:1.6; margin-top:28px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="dateline"><span>{day_label}</span><button id="theme" type="button">Dark mode</button></div>
  <header class="mast">
    <a class="logo" href="/"><span class="mark">Rx</span><span><span class="name">RxBriefing</span><div class="sub">Healthcare stock news · pharma, biotech, medtech, payers, health IT &amp; AI</div></span></a>
  </header>
  <nav class="sections"><ul>
    <li><a href="/">News</a></li><li><a href="/briefing/">Daily Briefing</a></li><li><a href="/companies/">Companies</a></li><li><a href="/archive/">Archive</a></li><li><a href="/pipeline/">Pipeline 101</a></li>
  </ul></nav>

  <h1>Daily Briefing: {day_label}</h1>
  <p class="byline">By Gallage Ariyaratne, RxBriefing. Original analysis of the day's wire, updated through the day. Not investment advice.</p>
  <p class="lede">{html.escape(lead)}</p>
  <p>{html.escape(mix_note)}</p>
  <p>{html.escape(coverage)}</p>
  <p>{html.escape(sector_note)}</p>

  <h2>The day by topic</h2>
  <table><tr><th>Topic</th><th>Stories</th><th>Share</th></tr>{tag_rows}</table>

  <h2>Most covered companies</h2>
  <table><tr><th>Ticker</th><th>Company</th><th>Stories</th></tr>{ticker_rows}</table>

  {movers_block}

  <h2>Regulatory and FDA</h2>
  {story_list(fda)}
  <h2>Clinical data</h2>
  {story_list(clinical)}
  <h2>Deals and financings</h2>
  {story_list(deals)}

  <h2>How this briefing is made</h2>
  <p>This page is RxBriefing's own analysis. Every story on the wire is tagged by company, sector and topic as it arrives from company releases, the FDA, SEC filings and trade publications. The counts, shares, rankings and comparisons above are computed from that tagged data, and the commentary is written from those numbers. Headlines link to the original source, which remains the authoritative version. See <a href="/about/">About</a> for sources and selection, and <a href="/archive/">the archive</a> for every story we have run.</p>

  <div class="daynav"><span>{nav_prev}</span><span>{nav_next}</span></div>

  <footer>RxBriefing is a news service, not a financial adviser. Nothing here is investment advice. Prices are delayed and may be inaccurate.<br>
  <a href="/about/">About</a> · <a href="/briefing/">Daily Briefing</a> · <a href="/privacy/">Privacy</a> · <a href="/contact/">Contact</a></footer>
</div>
<script>
  const root=document.documentElement, btn=document.getElementById('theme');
  function apply(t){{ if(t) root.dataset.theme=t; btn.textContent = root.dataset.theme==='dark' ? 'Light mode' : 'Dark mode'; }}
  apply(localStorage.getItem('rx-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : ''));
  btn.onclick=()=>{{ const t=root.dataset.theme==='dark'?'light':'dark'; localStorage.setItem('rx-theme',t); apply(t); }};
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
