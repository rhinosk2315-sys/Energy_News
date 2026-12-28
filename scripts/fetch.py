#!/usr/bin/env python3
"""News Signal collector.

Reads config/sources.yaml, fetches every enabled source, tags each headline with
sectors / topics from config/taxonomy.yaml, merges with the stored headlines,
drops anything older than the retention window and writes:

  data/headlines.json        – everything the website needs
  data/sources_status.json   – per-source health of the last run
"""
from __future__ import annotations

import datetime as dt
import hashlib
from urllib.parse import urljoin
import html as htmllib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

from learning import Learned
from preview import add_previews, clean_summary, expand_title

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36 NewsSignal/1.0")

TICKER_RE = re.compile(
    r"\b(NYSE American|NYSE Arca|NYSE|NASDAQ|Nasdaq|TSX-?V|TSXV|TSX|ASX|LSE|AIM|OTCQX|OTCQB|OTC|CSE|JSE|ASX)"
    r"\s*:\s*\$?([A-Z][A-Z0-9]{0,6}(?:\.[A-Z]{1,2})?)\b")


# ───────────────────────── helpers ─────────────────────────
def load_yaml(name: str):
    return yaml.safe_load((CONFIG / name).read_text(encoding="utf-8")) or {}


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def clean_text(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def norm_url(u: str) -> str:
    try:
        p = urllib.parse.urlsplit(u.strip())
        q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith(("utm_", "cmp", "mod", "ref", "src"))]
        path = p.path.rstrip("/") or "/"
        return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path,
                                        urllib.parse.urlencode(q), ""))
    except Exception:
        return u.strip()


def title_key(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", t.lower())[:140]


def make_id(url: str, title: str) -> str:
    return hashlib.sha1((norm_url(url) or title_key(title)).encode()).hexdigest()[:16]


# ───────────────────────── classification ─────────────────────────
def kw_regex(words, case_sensitive=False):
    parts = []
    for w in words or []:
        w = str(w).strip()
        if w.startswith("re:"):          # advanced: a raw regular expression
            parts.append(w[3:])
            continue
        if not case_sensitive:
            w = w.lower()
        if not w:
            continue
        star = w.endswith("*")
        w = w.rstrip("*")
        p = re.escape(w).replace(r"\ ", r"[\s\-]+")
        if star:
            p += r"[\w\-]*"
        parts.append(p)
    if not parts:
        return None
    parts.sort(key=len, reverse=True)
    return re.compile(r"(?<![\w&])(?:" + "|".join(parts) + r")(?![\w&])", 0 if case_sensitive else re.I)


class Classifier:
    def __init__(self, taxonomy: dict, companies: dict | None = None, learned=None):
        self.learned = learned        # self-learning watchlist (scripts/learning.py), optional
        self.last_learned = False
        self.subs = []    # (sector_id, sub_id, include_re, exclude_re)
        self.companies = []  # (sector_id, sub_id, case-sensitive name regex)
        for key, names in (companies or {}).items():
            if "/" in str(key) and names:
                sec, sub = str(key).split("/", 1)
                self.companies.append((sec, sub, kw_regex(names, case_sensitive=True)))
        self.topics = []  # (topic_id, sub_id, include_re)
        for sec in taxonomy.get("sectors", []):
            for sub in sec.get("subsectors", []):
                self.subs.append((sec["id"], sub["id"], kw_regex(sub.get("keywords")),
                                  kw_regex(sub.get("exclude"))))
        # "Weak" keywords (ambiguous words like "pipeline") only count when they are in the headline,
        # the text also has an energy-context word, and no veto word (biopharma, software...) appears.
        self.weak = {}    # "sector/sub" -> (weak_re, context_re, veto_re)
        for sec in taxonomy.get("sectors", []):
            for sub in sec.get("subsectors", []):
                if sub.get("weak_keywords"):
                    self.weak[f"{sec['id']}/{sub['id']}"] = (
                        kw_regex(sub.get("weak_keywords")), kw_regex(sub.get("weak_context")),
                        kw_regex(sub.get("weak_veto")))
        self.overrides = {}  # topic_id -> topics it removes when it matches
        for top in taxonomy.get("topics", []):
            if top.get("overrides"):
                self.overrides[top["id"]] = set(top["overrides"])
            for sub in top.get("subtopics", []):
                self.topics.append((top["id"], sub["id"], kw_regex(sub.get("keywords"))))

    def named_companies(self, text: str) -> list:
        """Sub-sectors from watchlist or learned companies named in the text (no keyword rules)."""
        found = []
        for sec, sub, rx in self.companies:
            if rx and rx.search(text) and f"{sec}/{sub}" not in found:
                found.append(f"{sec}/{sub}")
        if not found and self.learned is not None:
            found = self.learned.match(text, "")
        return found

    def curated_companies(self, text: str) -> list:
        """Hand-curated watchlist companies (config/companies.yaml) named in the text."""
        return [f"{sec}/{sub}" for sec, sub, rx in self.companies if rx and rx.search(text)]

    def learned_companies(self, title: str, summary: str = "") -> list:
        """Self-learned companies (data/learned_companies.json) named in the headline / summary."""
        return self.learned.match(title, summary) if self.learned is not None else []

    def _weak_hit(self, key: str, title: str, text: str) -> bool:
        rules = self.weak.get(key)
        if not rules:
            return False
        weak, ctx, veto = rules
        if not weak or not weak.search(title):          # ambiguous word must be in the headline
            return False
        if veto and veto.search(text):                  # drug / software / sales context
            return False
        return bool(ctx is None or ctx.search(text))    # and the text must show energy context

    def classify(self, title: str, summary: str):
        text = f"{title} . {summary}"
        sectors, subs = [], []
        specific = False
        for sec, sub, inc, exc in self.subs:
            if not inc and f"{sec}/{sub}" not in self.weak:
                continue
            t = exc.sub(" ", text) if exc else text
            if (inc and inc.search(t)) or self._weak_hit(f"{sec}/{sub}", title, t):
                if sub == "general":          # only use the catch-all if nothing else hit
                    continue
                specific = True
                subs.append(f"{sec}/{sub}")
                if sec not in sectors:
                    sectors.append(sec)
        for sec, sub, rx in self.companies:
            key = f"{sec}/{sub}"
            if rx and key not in subs and rx.search(text):
                specific = True
                subs.append(key)
                if sec not in sectors:
                    sectors.append(sec)
        self.last_learned = False
        if not specific and self.learned is not None:
            for key in self.learned.match(title, summary):
                specific = True
                self.last_learned = True
                subs.append(key)
                if key.split("/")[0] not in sectors:
                    sectors.append(key.split("/")[0])
        if not specific:
            for sec, sub, inc, exc in self.subs:
                if sub == "general" and inc:
                    t = exc.sub(" ", text) if exc else text
                    if inc.search(t):
                        subs.append(f"{sec}/{sub}")
                        sectors.append(sec)
        topics, subtopics = [], []
        # Topic matching weights the headline: sub-topics from the title, or from the
        # summary only when the title gives no primary topic.
        for scope in (title, text):
            for top, sub, inc in self.topics:
                if inc and inc.search(scope):
                    key = f"{top}/{sub}"
                    if key not in subtopics:
                        subtopics.append(key)
                    if top not in topics and top != "other":
                        topics.append(top)
            if topics:
                break
        for top, removed in self.overrides.items():
            if top in topics:
                topics = [t for t in topics if t not in removed]
                subtopics = [t for t in subtopics if t.split("/")[0] not in removed]
        if not topics:
            topics = ["other"]
        return sectors, subs, topics, subtopics


def tickers(text: str):
    out = []
    for ex, tk in TICKER_RE.findall(text):
        ex = ex.upper().replace("TSX-V", "TSXV")
        v = f"{ex}:{tk}"
        if v not in out:
            out.append(v)
    return out[:6]



# A corporate release headline: an announcement verb or a company-style name.
RELEASE_VERB_RE = re.compile(
    r"\b(?:announces?|announced|reports?|declares?|completes?|closes?|prices?|launches?|appoints?|names?|"
    r"to (?:acquire|be acquired|host|participate|present|divest|sell|buy)|acquires?|enters? into|signs?|files?|"
    r"provides?|schedules?|raises?|commences?|expands?|extends?|receives?|secures?|updates?|welcomes?|"
    r"increases?|approves?|elects?|adopts?|withdraws?|issues?|sets?|plans?)\b", re.I)
CORP_NAME_RE = re.compile(r"\b(?:Inc\.?|Corp\.?|Corporation|Ltd\.?|LLC|L\.P\.|LP|Partners|Holdings|Company|Co\.|plc|PLC|Trust|Resources|Energy|Petroleum|Midstream)\b")


# Market-wrap / macro headlines ("Gold hits near three-week low; U.S. inflation data in focus"): a commodity or
# index moves, which is not a company event. A learned company name alone never makes these company news.
MACRO_RE = re.compile(
    r"\b(?:gold|silver|platinum|palladium|copper|oil|crude|brent|wti|natural gas|lng|uranium|lithium|iron ore|coal|"
    r"opec\+?|inflation|fed|federal reserve|central banks?|rate (?:hike|cut)s?|treasur(?:y|ies)|dollar|yields?|futures|"
    r"commodit(?:y|ies)|stocks?|equities|wall street|markets?)\b", re.I)


def is_company_news(clf, title: str, summary: str, group: str, tks: list, company_feed: bool = False) -> bool:
    """True for company primary releases and for articles whose HEADLINE names an energy company.

    Evidence, strongest first:
      - the source is built from company tickers, or a ticker is cited;
      - a hand-curated watchlist company (config/companies.yaml) is named in the headline;
      - press-release wire / company IR item: a watchlist or learned company is named anywhere in the text, or the
        headline reads like a corporate release (announcement verb or company-style name);
      - news outlet / aggregator: a learned company is named in the headline AND the headline is not a market wrap.
    """
    text = f"{title} . {summary}"
    if company_feed or tks:           # company_feed: source is built from company tickers
        return True
    if clf.curated_companies(title):
        return True
    if group in ("Press Release Wire", "Company IR"):
        if clf.curated_companies(text) or clf.learned_companies(title, summary):
            return True
        return bool(RELEASE_VERB_RE.search(title) or CORP_NAME_RE.search(title))
    if not MACRO_RE.search(title) and clf.learned_companies(title, summary):
        return True
    return False


# Fund / private-equity headlines ("portfolio company", "final close") are kept only with an energy word in the
# headline itself, or a named energy investor (config/companies.yaml) in the headline or summary.
ENERGY_CTX_RE = re.compile(
    r"\b(?:energy|oil|gas|lng|petroleum|crude|power|utilit\w+|solar|wind|nuclear|uranium|hydro\w*|geothermal|"
    r"renewables?|batter\w+|storage|grid|pipelines?|midstream|upstream|refin\w+|drilling|mining|miners?|mines?|"
    r"metals?|gold|silver|copper|lithium|nickel|cobalt|coal|steel|rare earths?|minerals?|hydrogen|carbon|ccus|"
    r"biofuels?|ethanol|e&p)\b", re.I)


# Headlines of three words or fewer that name no event ("AFRICA ENERGY BANK", "BP Station Chesieres") carry no news.
NEWS_VERB_RE = re.compile(
    r"\b(?:cuts?|buys?|sells?|hits?|wins?|falls?|rises?|jumps?|plunges?|surges?|slumps?|lifts?|boosts?|halts?|"
    r"pauses?|restarts?|delays?|cancels?|rejects?|bids?|merges?|sues?|sued|fined|probe|strike|outage|explosion|"
    r"fire|spill|resigns?|quits?|hires?|fires?|lays? off|layoffs?|beats?|misses?|warns?|soars?|tumbles?|slides?|"
    r"gains?|drops?|climbs?|posts?|books?|taps?|eyes?|weighs?|seeks?|plans?|unveils?|opens?|shuts?|bans?|"
    r"announces?|reports?|declares?|completes?|acquires?|signs?|raises?|launches?)\b", re.I)


# A title that is only a company's legal name ("Vista Energy Argentina SAU") is a profile page, not a headline.
LEGAL_END_RE = re.compile(r"(?:\s|,)(?:SAU|S\.A\.U\.|SA|S\.A\.|Inc\.?|Corp\.?|Corporation|Ltd\.?|Limited|LLC|LP|L\.P\.|"
                          r"plc|PLC|AG|ASA|N\.V\.|NV|GmbH|SpA)$")
EVENT_RE = re.compile(r"\b(?:acqui\w*|merg\w*|clos\w*|purchas\w*|sale|sells?|deal|agreement|joins?|invest\w*|appoint\w*|"
                      r"update|results|award\w*|to|by|takes?|enters?|forms?|offer\w*|stake)\b", re.I)


def is_bare_name(title: str) -> bool:
    return (len(title.split()) <= 8 and bool(LEGAL_END_RE.search(title))
            and not NEWS_VERB_RE.search(title) and not EVENT_RE.search(title))


# Bloomberg topic and company-profile pages have bare names as titles ("Oil and Gas Field Services").
# A real headline has a number, punctuation, a linking word or a verb.
HEADLINE_RE = re.compile(
    r"[\d$%£€:;?!\"“”‘]|\b(?:as|to|on|after|amid|over|in|from|with|says?|said|will|is|are|be|may|could|"
    r"cuts?|buys?|sells?|hits?|wins?|falls?|rises?|jumps?|surges?|slumps?|lifts?|boosts?|halts?|sees?|faces?|"
    r"gets?|adds?|ends?|peaks?|stalls?|grows?|shrinks?|rebounds?|extends?|agrees?|weighs?|seeks?|plans?|"
    r"posts?|gains?|drops?|climbs?|soars?|tumbles?|slides?|warns?|beats?|misses?|taps?|eyes?|unveils?|"
    r"opens?|shuts?|bids?|sues?|delays?|cancels?|rejects?|restarts?|signs?|raises?|launches?|acquires?|"
    r"announces?|reports?|completes?|names?|hires?|holds?|keeps?|nears?|explores?|files?)\b", re.I)


def is_bloomberg_page(publisher: str, title: str) -> bool:
    return (publisher or "").startswith("Bloomberg") and not HEADLINE_RE.search(title)


def is_low_content(title: str) -> bool:
    words = re.findall(r"[^\W_][\w'’&.\-/+]*", title)
    return len(words) <= 3 and not re.search(r"[\d%$£€₹]", title) and not NEWS_VERB_RE.search(title)


# ───────────────────────── language filter ─────────────────────────
# Lightweight check with no extra dependencies: counts common English words
# against common words of other Latin-script languages, and rejects text that
# is mostly non-Latin script (Chinese, Japanese, Cyrillic, Arabic, ...).
_EN = set("""the a an and of to in for on with by at from as is are was were be has have had will
would its it this that new announces announced reports report results quarter year first second third fourth
million billion company shares share inc corp ltd plc acquire acquisition agreement deal sells buys says
over after amid into up down more than not but or record sales energy oil gas power""".split())
_FOREIGN = set("""le la les des du une un et est sont dans pour sur avec par au aux ce cette qui que nous son sa ses
annonce résultats trimestre société milliards millions leur plus
el los las del una con por para como según sobre sus anuncia resultados trimestre empresa millones
der die das und ist sind mit für auf von zum zur ein eine einer den dem des gibt nach bei wird werden unternehmen
il di della delle dei degli nel nella con per sono anche annuncia risultati società milioni
o os da do das dos em uma com para pelo pela anuncia resultados empresa milhões de na nos nas ao
het een van en op voor met zijn wordt naar bij ook
och att det för med som på är av till""".split()) - _EN
_WORD = re.compile(r"[^\W\d_]+", re.U)


def is_english(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return True
    latin = sum(1 for c in letters if ord(c) < 0x250)
    if latin / len(letters) < 0.7:              # mostly non-Latin script
        return False
    words = [w.lower() for w in _WORD.findall(text)]
    en = sum(1 for w in words if w in _EN)
    fo = sum(1 for w in words if w in _FOREIGN)
    accented = sum(1 for c in letters if 0xC0 <= ord(c) < 0x250)
    if fo >= 2 and fo > en:
        return False
    if fo >= 1 and en == 0 and accented >= 2:   # short foreign headline with accents
        return False
    return True

# ───────────────────────── fetching ─────────────────────────
_GN_LOCK = threading.Lock()
_GN_LAST = [0.0]
GN_GAP_SECONDS = 1.5          # pause between Google News requests (they rate-limit bursts)


def http_get(url: str, timeout: int) -> bytes:
    if url.startswith("file://"):
        return Path(url[7:]).read_bytes()
    is_gn = "news.google.com" in url
    for attempt in range(3):
        if is_gn:   # one Google News request at a time, spaced out
            with _GN_LOCK:
                wait = _GN_LAST[0] + GN_GAP_SECONDS - time.time()
                if wait > 0:
                    time.sleep(wait)
                _GN_LAST[0] = time.time()
                r = _get(url, timeout)
        else:
            r = _get(url, timeout)
        if r.status_code in (429, 503) and attempt < 2:
            time.sleep(10 * (attempt + 1))      # back off, then retry
            continue
        r.raise_for_status()
        return r.content
    r.raise_for_status()
    return r.content


def _get(url: str, timeout: int):
    return requests.get(url, timeout=timeout, headers={
        "User-Agent": UA,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })


def entry_date(e) -> dt.datetime | None:
    for k in ("published_parsed", "updated_parsed", "created_parsed"):
        v = e.get(k)
        if v:
            try:
                return dt.datetime(*v[:6], tzinfo=dt.timezone.utc)
            except Exception:
                pass
    for k in ("published", "updated", "dc_date"):
        if e.get(k):
            try:
                d = dateparser.parse(e[k])
                return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
            except Exception:
                pass
    return None


PUBLISHER_ALIASES = {
    "Bloomberg.com": "Bloomberg", "Bloomberg News": "Bloomberg",
    "The Wall Street Journal": "WSJ", "Wall Street Journal": "WSJ",
    "The New York Times": "New York Times", "FT": "Financial Times", "FT.com": "Financial Times",
    "Reuters.com": "Reuters", "PRNewswire": "PR Newswire", "PR Newswire UK": "PR Newswire",
    "Business Wire": "Business Wire", "GlobeNewswire": "GlobeNewswire", "Globe Newswire": "GlobeNewswire",
    "Yahoo Finance": "Yahoo Finance", "Yahoo": "Yahoo Finance",
    "CNBC.com": "CNBC", "Forbes.com": "Forbes", "Barron's Online": "Barron's", "Barrons": "Barron's",
    "The Economist": "The Economist", "Economist": "The Economist",
    "The Motley Fool": "Motley Fool", "Motley Fool": "Motley Fool", "Fool.com": "Motley Fool",
}


def google_news_url(src: dict, settings: dict) -> str:
    g = settings.get("google_news", {})
    q = src["query"]
    # GN_WINDOW (e.g. "30d") is set by the "backfill" option of a manual run
    window = (os.environ.get("GN_WINDOW") or "").strip() or src.get("window") or g.get("window")
    if window:
        q += f" when:{window}"
    params = {"q": q, "hl": g.get("hl", "en-US"), "gl": g.get("gl", "US"), "ceid": g.get("ceid", "US:en")}
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(params)


def fetch_feed(src: dict, settings: dict):
    url = google_news_url(src, settings) if src["type"] == "google_news" else src["url"]
    raw = http_get(url, settings.get("request_timeout", 25))
    feed = feedparser.parse(raw)
    if feed.bozo and not feed.entries:
        raise ValueError(f"unreadable feed: {feed.get('bozo_exception')}")
    out = []
    for e in feed.entries:
        title = clean_text(e.get("title"))
        link = e.get("link") or ""
        if not title or not link:
            continue
        publisher = src["name"]
        if src["type"] == "google_news":
            st = (e.get("source") or {}).get("title") or ""
            if st and src.get("publisher_from_feed"):
                publisher = PUBLISHER_ALIASES.get(st, st)
            if st and title.endswith(" - " + st):
                title = title[: -len(st) - 3].strip()
            elif " - " in title:
                title = title.rsplit(" - ", 1)[0].strip()
            summary = ""  # Google News summaries just repeat the title
        else:
            summary = clean_text(e.get("summary") or e.get("description"))
        out.append({"title": title, "url": link, "summary": summary,
                    "published": entry_date(e), "publisher": publisher})
    return out


DATE_TEXT_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},\s+\d{4}"
    r"(?:\s+(?:at\s+)?\d{1,2}:\d{2}\s*[AaPp]\.?[Mm]\.?)?(?:\s+[A-Z]{2,4}\b)?")


def _parse_date(text: str, tz_name: str | None):
    try:
        d = dateparser.parse(text, fuzzy=True)
    except Exception:
        return None
    if d is None:
        return None
    if d.tzinfo is None:
        if tz_name:
            from zoneinfo import ZoneInfo
            d = d.replace(tzinfo=ZoneInfo(tz_name))
        else:
            d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def fetch_html(src: dict, settings: dict):
    """Read a plain news-list page with CSS selectors (for sites without RSS).

    item_selector   one element per release (required)
    title_selector  element inside the item whose text is the headline (default "a")
    link_selector   element inside the item whose href is the link (default "a")
    date_selector   optional element holding the date (text or datetime attribute)
    date_from_text  true = find a date like "December 10, 2026 7:55 PM" near the item
    timezone        time zone of dates on the page, e.g. America/New_York
    """
    raw = http_get(src["url"], settings.get("request_timeout", 25))
    soup = BeautifulSoup(raw, "html.parser")
    tz = src.get("timezone")
    out, seen = [], set()
    for node in soup.select(src["item_selector"]):
        t = node.select_one(src.get("title_selector", "a")) or (node if node.name == "a" else None)
        a = node.select_one(src.get("link_selector", "a")) or (node if node.name == "a" else None)
        if not t or not a or not a.get("href"):
            continue
        url = urllib.parse.urljoin(src["url"], a["href"])
        title = clean_text(t.get_text(" "))
        if not title or url in seen:
            continue
        seen.add(url)
        d = None
        if src.get("date_selector"):
            dn = node.select_one(src["date_selector"])
            if dn:
                d = _parse_date(dn.get("datetime") or dn.get_text(" ", strip=True), tz)
        if d is None and src.get("date_from_text"):
            scope = node
            for _ in range(4):  # look in the item, then up to 3 parent levels
                m = DATE_TEXT_RE.search(scope.get_text(" ", strip=True))
                if m:
                    d = _parse_date(m.group(0), tz)
                    break
                if scope.parent is None:
                    break
                scope = scope.parent
        out.append({"title": title, "url": url, "summary": "", "published": d, "publisher": src["name"]})
    if not out:
        raise ValueError("no items matched item_selector (page layout may have changed)")
    return out


TT_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})\s*-\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])")
TT_ANCHOR_RE = re.compile(r"""<a\b[^>]*?href\s*=\s*(["'])(.*?)\1[^>]*>(.*?)</a>""", re.I | re.S)
TT_MD_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
TT_WRITE_RE = re.compile(r"document\.write\('((?:[^'\\]|\\.)*)'\)", re.S)


def parse_tickertech(js: str, tz_name: str = "America/New_York"):
    """Read a TickerTech headline script (`document.write('...')` lines holding a date and a link per story).

    The date shows month/day/time only, so the year comes from the story id in the link
    (e.g. story=202612bwire14019556r1.xml -> 2026). Headline links are pointed at the RBC site.
    """
    from zoneinfo import ZoneInfo
    # join the document.write fragments back into the page text
    parts = TT_WRITE_RE.findall(js)
    text = "".join(parts) if parts else js
    text = text.replace("\\'", "'").replace("\\n", "\n").replace("\\;", ";")
    # find every dated entry: a date followed by the next link
    out, seen = [], set()
    dates = [(m.start(), m) for m in TT_DATE_RE.finditer(text)]
    links = [(m.start(), m.group(2), m.group(3)) for m in TT_ANCHOR_RE.finditer(text)]
    if not links:
        links = [(m.start(), m.group(2), m.group(1)) for m in TT_MD_RE.finditer(text)]
    for pos, href, label in links:
        title = clean_text(re.sub(r"<[^>]+>", " ", label))
        if not title or "story=" not in href:
            continue
        href = urljoin("https://www.tickertech.com/rb/cgi/", htmllib.unescape(href))
        url = re.sub(r"^https?://(?:www\.)?tickertech\.com/rb/cgi/News\.aspx",
                     "https://www.rbcrichardsonbarr.com/IndustryResearch/News.aspx", href)
        if url in seen:
            continue
        seen.add(url)
        prev = [m for st, m in dates if st < pos]
        d = None
        if prev:
            mo, dy, hh, mm, ap = prev[-1].groups()
            ym = re.search(r"story=(20\d{2})(0[1-9]|1[0-2])", href)
            year = int(ym.group(1)) if ym else dt.datetime.now(dt.timezone.utc).year
            h = int(hh) % 12 + (12 if ap.lower() == "pm" else 0)
            try:
                d = dt.datetime(year, int(mo), int(dy), h, int(mm), tzinfo=ZoneInfo(tz_name)).astimezone(dt.timezone.utc)
            except ValueError:
                d = None
        out.append({"title": title, "url": url, "summary": "", "published": d, "publisher": "RBC Richardson Barr"})
    return out


def fetch_tickertech(src: dict, settings: dict):
    raw = http_get(src["url"], settings.get("request_timeout", 25))
    items = parse_tickertech(raw.decode("utf-8", "replace"), src.get("timezone", "America/New_York"))
    if not items:
        raise ValueError("no headlines found (feed layout may have changed or access was denied)")
    return items


def fetch_source(src: dict, settings: dict):
    t0 = time.time()
    try:
        if src["type"] == "html":
            items = fetch_html(src, settings)
        elif src["type"] == "tickertech":
            items = fetch_tickertech(src, settings)
        else:
            items = fetch_feed(src, settings)
        return src, items, None, int((time.time() - t0) * 1000)
    except Exception as ex:  # one bad feed must never stop the run
        return src, [], f"{type(ex).__name__}: {str(ex)[:200]}", int((time.time() - t0) * 1000)


# ───────────────────────── main ─────────────────────────
LEARN_GROUPS = ("Press Release Wire", "Company IR")


def due(src: dict, prev: dict, now: dt.datetime) -> bool:
    """Sources with interval_minutes are only fetched when that much time has passed."""
    every = src.get("interval_minutes")
    # last_fetch = when it was really fetched (None = never). Status files from before this
    # setting existed only have last_run.
    last = prev["last_fetch"] if "last_fetch" in prev else prev.get("last_run")
    if not every or not last:
        return True
    try:
        return now - parse_iso(last) >= dt.timedelta(minutes=float(every) - 3)
    except Exception:
        return True


def main() -> int:
    settings = load_yaml("settings.yaml")
    taxonomy = load_yaml("taxonomy.yaml")
    # settings.yaml "subsector_excludes": extra exclude words per sub-sector (e.g. "mining/coal_steel")
    for _sec in taxonomy.get("sectors", []):
        for _sub in _sec.get("subsectors", []):
            _extra = (settings.get("subsector_excludes") or {}).get(f"{_sec['id']}/{_sub['id']}")
            if _extra:
                _sub["exclude"] = list(_sub.get("exclude") or []) + list(_extra)
    sources = [s for s in load_yaml("sources.yaml").get("sources", []) if s.get("enabled", True)]
    src_by_id = {s["id"]: s for s in sources}
    off_ids = {s["id"] for s in load_yaml("sources.yaml").get("sources", []) if not s.get("enabled", True)}
    companies = load_yaml("companies.yaml") if (CONFIG / "companies.yaml").exists() else {}
    excl = re.compile("|".join(settings.get("exclude_patterns") or ["$^"]), re.I)
    url_excl = re.compile("|".join(settings.get("exclude_url_patterns") or ["$^"]), re.I)
    # Publishers to drop everywhere, including headlines already stored (matched on the publisher name).
    block_pubs = [str(x).lower() for x in (settings.get("exclude_publishers") or [])]
    # Publishers kept only for headlines matching a pattern, e.g. Motley Fool -> earnings call transcripts.
    limit_pubs = [(str(k).lower(), re.compile("|".join(v if isinstance(v, list) else [v]), re.I))
                  for k, v in (settings.get("limit_publishers") or {}).items()]
    # Patterns dropped only for one publisher, e.g. Financial Times -> regulatory "Company Announcement" notices.
    pub_excl = [(str(k).lower(), re.compile("|".join(v if isinstance(v, list) else [v]), re.I))
                for k, v in (settings.get("publisher_exclude_patterns") or {}).items()]

    def pub_blocked(name, title=""):
        n = (name or "").lower()
        if any(b in n for b in block_pubs):
            return True
        if any(k in n and rx.search(title) for k, rx in pub_excl):
            return True
        return any(k in n and not rx.search(title) for k, rx in limit_pubs)
    # Sources flagged allowed_only (Google News across all publishers) keep only wires and major outlets.
    allowed_pubs = [str(x).lower() for x in (settings.get("allowed_publishers") or [])]
    now = utcnow()
    now_iso = iso(now)
    cutoff = now - dt.timedelta(days=settings.get("retention_days", 30))
    summary_chars = settings.get("summary_chars", 240)
    english_only = settings.get("english_only", True)
    learning_on = settings.get("self_learning", True)

    DATA.mkdir(exist_ok=True)
    learned = Learned(DATA / "learned_companies.json", settings) if learning_on else None
    clf = Classifier(taxonomy, companies, learned)
    old_items, old_status = [], {}
    hp, sp = DATA / "headlines.json", DATA / "sources_status.json"
    if hp.exists():
        try:
            old_items = json.loads(hp.read_text(encoding="utf-8")).get("items", [])
        except Exception:
            print("warning: could not read previous headlines.json, starting fresh")
    if sp.exists():
        try:
            old_status = {s["id"]: s for s in json.loads(sp.read_text(encoding="utf-8")).get("sources", [])}
        except Exception:
            pass

    # Sources on a slower schedule (interval_minutes) are spread across runs: at most
    # max_slow_per_run of them per run, longest-waiting first, so they never all fire at once.
    fast = [s for s in sources if not s.get("interval_minutes")]
    slow_due = [s for s in sources if s.get("interval_minutes") and due(s, old_status.get(s["id"], {}), now)]
    def overdue(s):   # never fetched first, then the most overdue relative to its own interval
        prev = old_status.get(s["id"], {})
        last = prev["last_fetch"] if "last_fetch" in prev else prev.get("last_run")
        if not last:
            return float("inf")
        try:
            return (now - parse_iso(last)).total_seconds() / 60 / float(s["interval_minutes"])
        except Exception:
            return float("inf")
    slow_due.sort(key=overdue, reverse=True)
    if (os.environ.get("GN_WINDOW") or "").strip():   # manual backfill run: fetch everything once
        to_fetch = list(sources)
    else:
        to_fetch = fast + slow_due[: settings.get("max_slow_per_run", 8)]
    skipped = [s for s in sources if s not in to_fetch]
    with ThreadPoolExecutor(max_workers=settings.get("workers", 8)) as pool:
        results = list(pool.map(lambda s: fetch_source(s, settings), to_fetch))

    # Build candidate list: existing items first (keep first_seen), then fresh ones.
    candidates = [dict(it, _fresh=False) for it in old_items]
    for c in candidates:   # stored RBC links that were saved as relative addresses
        if str(c.get("url", "")).startswith("News.aspx"):
            c["url"] = "https://www.rbcrichardsonbarr.com/IndustryResearch/" + c["url"]
    for c in candidates:   # finish Google News headlines cut short, from publisher links saved earlier
        if c.get("preview_url") and "news.google.com" in c.get("url", ""):
            c["title"] = expand_title(c["title"], c["preview_url"])
    status = []
    for src, items, err, ms in results:
        for it in items:
            pub = it["published"] or now
            if pub > now + dt.timedelta(hours=6):
                pub = now
            candidates.append({
                "id": make_id(it["url"], it["title"]),
                "title": it["title"][:400],
                "url": it["url"],
                "summary": it["summary"][:summary_chars],     # left as published: used for tagging
                **({"preview": p} if (p := clean_summary(it["summary"], summary_chars)) else {}),
                "source": src["id"],
                "publisher": it["publisher"],
                "group": src.get("group", "Other"),
                "published": iso(pub),
                "first_seen": now_iso,
                "_fresh": True,
            })
        prev = old_status.get(src["id"], {})
        status.append({
            "id": src["id"], "name": src["name"], "group": src.get("group", "Other"), "type": src["type"],
            "ok": err is None, "error": err, "fetched": len(items), "kept": 0, "new": 0, "ms": ms,
            "last_run": now_iso, "last_fetch": now_iso,
            "last_success": now_iso if err is None else prev.get("last_success"),
        })
    for src in skipped:   # not due this run: carry the previous result forward
        prev = old_status.get(src["id"], {})
        status.append(dict(prev, id=src["id"], name=src["name"], group=src.get("group", "Other"), type=src["type"],
                           kept=0, new=0, skipped=True, last_run=now_iso,
                           last_fetch=prev["last_fetch"] if "last_fetch" in prev else prev.get("last_run")))

    def build():
        """Filter, tag and de-duplicate all candidates. Returns (items by id, per-source counts, learnable items)."""
        counts = {s["id"]: [0, 0] for s in sources}   # kept, new
        by_id, by_title, learnable = {}, {}, []
        for c in candidates:
            try:
                pub = parse_iso(c["published"])
            except Exception:
                continue
            if pub < cutoff or excl.search(c["title"]) or url_excl.search(c.get("url") or "") or pub_blocked(c.get("publisher"), c["title"]) or is_low_content(c["title"]) or is_bare_name(c["title"]):
                continue
            if is_bloomberg_page(c.get("publisher"), c["title"]):
                continue
            if english_only and not is_english(c["title"] + " " + c.get("summary", "")):
                continue
            if c["source"] in off_ids:   # stored headlines from sources that have been turned off
                continue
            src = src_by_id.get(c["source"], {})
            if (src.get("allowed_only") and allowed_pubs
                    and not any(a in (c.get("publisher") or "").lower() for a in allowed_pubs)):
                continue
            sectors, subs, topics, subtopics = clf.classify(c["title"], c.get("summary", ""))
            via_learned = clf.last_learned
            broad_wire = src.get("group") == "Press Release Wire" and src.get("require_match", True)
            if broad_wire and subs and c.get("summary"):
                # From broad feeds, one generic word in the summary ("Gold Pickup Sale") is not enough:
                # keyword rules must hit the headline; the summary may only add a named company or ticker.
                t_secs, t_subs, _, _ = clf.classify(c["title"], "")
                if not t_subs:
                    named = clf.named_companies(c["title"] + " . " + c.get("summary", ""))
                    subs = named
                    sectors = sorted({x.split("/")[0] for x in named})
            if (subs and all(x.startswith("investors/") for x in subs) and not via_learned
                    and not ENERGY_CTX_RE.search(c["title"])
                    and not clf.curated_companies(c["title"] + " . " + c.get("summary", ""))):
                continue    # fund / PE headline with no energy link
            via_rules = bool(subs) and not via_learned and subs != ["transition/general"]
            require = src.get("require_match", True) or not src
            # The bare word "energy" is too weak a signal from broad press-release feeds
            # (e.g. "Energy Regulation in Human Brain Cells"); wires' own energy categories may use it.
            if (require and subs == ["transition/general"] and src.get("group") == "Press Release Wire"
                    and not src.get("energy_feed")):
                subs = []
            if not subs:
                if require:          # needs a real match: no fallback sector
                    continue
                ds = src.get("default_sector") or "transition/general"
                subs, sectors = [ds], [ds.split("/")[0]]
            tks = tickers(c["title"] + " " + c.get("summary", ""))
            c.update(sectors=sectors, subsectors=subs, topics=topics, subtopics=subtopics, tickers=tks,
                     company=is_company_news(clf, c["title"], c.get("summary", ""), src.get("group", c.get("group", "")), tks,
                                             bool(src.get("company_feed"))))
            if via_learned:
                c["learned"] = True
            else:
                c.pop("learned", None)
            # Learn from fresh press releases that are clearly energy/mining: matched a rule, or came
            # from an energy-category feed (require_match: false).
            teaches = (c["_fresh"] and src.get("group") in LEARN_GROUPS
                       and (via_rules or not src.get("require_match", True) or src.get("energy_feed")))
            tk = title_key(c["title"])
            existing = by_id.get(c["id"]) or by_title.get(tk)
            if existing and c.get("summary") and len(c.get("preview", "")) > len(existing.get("preview", "")):
                existing["preview"] = c["preview"]     # cleaned from the full text, so more complete
            if teaches and not existing:   # only releases that are new this run (feeds re-list old ones)
                learnable.append((c, subs[0], not via_rules))   # weak evidence when no specific rule matched
            if existing:
                existing["first_seen"] = min(existing["first_seen"], c["first_seen"])
                old_src = src_by_id.get(existing["source"], {})
                better = (src.get("type") != "google_news" and old_src.get("type") == "google_news")
                if src.get("weak_link"):
                    better = False        # e.g. RBC: a pointer page, never replaces the original release
                elif old_src.get("weak_link"):
                    better = True         # any real copy of the release beats the RBC pointer
                if better:
                    keep = {k: existing[k] for k in ("first_seen",)}
                    existing.update({k: v for k, v in c.items() if k != "first_seen"}, **keep)
                if c["_fresh"] and c["source"] in counts:
                    counts[c["source"]][0] += 1
                continue
            if c["_fresh"] and c["source"] in counts:
                counts[c["source"]][0] += 1
                counts[c["source"]][1] += 1
            by_id[c["id"]] = c
            by_title[tk] = c
        return by_id, counts, learnable

    by_id, counts, learnable = build()
    learned_new = 0
    if learned is not None:
        if not learned.data:   # first run with learning: learn from everything already stored too
            for c in candidates:
                if c.get("group") in LEARN_GROUPS and c.get("subsectors") and not c.get("learned"):
                    learned.learn(c["title"], c.get("summary", ""), c["subsectors"][0], c["first_seen"])
        for c, sub, weak in learnable:
            learned_new += learned.learn(c["title"], c.get("summary", ""), sub, now_iso, require_energy_name=weak)
        learned.prune(now_iso, settings.get("learned_keep_days", 365))
        if learned.changed:
            learned.refresh()
            by_id, counts, _ = build()   # second pass: headlines from newly learned companies are kept now
        learned.save(now_iso)

    for st in status:
        if st["id"] in counts and not st.get("skipped"):
            st["kept"], st["new"] = counts[st["id"]]

    items = sorted(by_id.values(), key=lambda x: x["published"], reverse=True)
    items = items[: settings.get("max_items", 25000)]
    for it in items:
        it.pop("_fresh", None)
    for it in items:      # headlines stored before the clean-up existed
        if it.get("summary") and "preview" not in it:
            p = clean_summary(it["summary"], summary_chars)
            if p:
                it["preview"] = p
    print(f"previews added: {add_previews(items, settings)}")

    sources_meta = [{"id": s["id"], "name": s["name"], "group": s.get("group", "Other")} for s in sources]
    out = {
        "generated_at": now_iso,
        "retention_days": settings.get("retention_days", 30),
        "taxonomy": {
            "sectors": [{"id": s["id"], "name": s["name"],
                         "subsectors": [{"id": f"{s['id']}/{u['id']}", "name": u["name"]} for u in s.get("subsectors", [])]}
                        for s in taxonomy.get("sectors", [])],
            "topics": [{"id": t["id"], "name": t["name"],
                        "subtopics": [{"id": f"{t['id']}/{u['id']}", "name": u["name"]} for u in t.get("subtopics", [])]}
                       for t in taxonomy.get("topics", [])],
        },
        "sources": sources_meta,
        "items": items,
    }
    hp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    status_out = {"generated_at": now_iso, "sources": status}
    if learned is not None:
        status_out["learned"] = dict(learned.summary(), new_this_run=learned_new,
                                     headlines_kept_by_learning=sum(1 for i in items if i.get("learned")))
    sp.write_text(json.dumps(status_out, ensure_ascii=False, indent=1), encoding="utf-8")

    ok = sum(1 for s in status if s.get("ok"))
    new = sum(s.get("new", 0) for s in status)
    print(f"{len(items)} headlines stored ({new} new) · {ok}/{len(status)} sources OK · "
          f"{len(to_fetch)} fetched, {len(skipped)} not due")
    if learned is not None:
        print(f"self-learning: {len(learned.data)} companies known ({learned_new} new this run), "
              f"{status_out['learned']['headlines_kept_by_learning']} stored headlines kept thanks to learning")
    for s in status:
        flag = "-- " if s.get("skipped") else ("OK " if s.get("ok") else "ERR")
        print(f"  {flag} {s['id']:<24} fetched={s.get('fetched', 0):<4} kept={s.get('kept', 0):<4} "
              f"new={s.get('new', 0):<4} {s.get('error') or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
