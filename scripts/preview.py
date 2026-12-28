"""Short previews for Google News headlines, which arrive with a title only.

For each headline: turn the Google News link into the publisher's link, then read the page's
description. Results are kept in item["preview"], separate from "summary", so they never change
filtering or tagging. Google's link format is unofficial and can change; every failure is harmless.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse

import requests
from bs4 import BeautifulSoup

# Paywalled outlets, and ones that refuse automated reading: their pages are not read.
SKIP = ("Reuters", "Bloomberg", "WSJ", "Financial Times", "New York Times", "Barron's", "The Economist")


# Legal gates, cookie banners and the like: not a description of the story.
BOILER = re.compile(r"cookie|subscribe|sign up|javascript|all rights reserved|please declare|I confirm I am|"
                    r"for personal use|terms of use|disclaimer|is pleased to provide|"
                    r"PR and IR tools|communications? needs|jobs (?:in .{1,40} )?on rigzone|engineering jobs|"
                    r"comprehensive details of regulatory|deemed to constitute inside information", re.I)
# Wire datelines ("TORONTO, ON / ACCESS Newswire / December 26, 2026 /") use up the preview space.
DATELINE = re.compile(r"^.{0,80}?/\s*(?:ACCESS ?Newswire|ACCESSWIRE|CNW|PRNewswire|GLOBE NEWSWIRE)\s*/(?:[^/]{0,40}\d{4}\s*/)?\s*", re.I)


# Press-release clutter that pushes the news out of the two lines shown on a card.
CLUTTER = re.compile(r"Newswire\s*/|\bis pleased\b|\bWKN\b|\((?:CSE|TSX|TSXV|OTCQB|OTCQX|ASX|NYSE|Nasdaq|NASDAQ)\s*:")
_PLACE_DATE = re.compile(r"^[A-Z][^()]{0,70}?(?:January|February|March|April|May|June|July|August|September|October|"
                         r"November|December|(?:Jan|Feb|Mar|Apr|Aug|Sept?|Oct|Nov|Dec)\.?)\s+\d{1,2},\s+\d{4}\s*(?:\([^)]*\))?\s*(?:--|[-–—/:])+\s*")
_BRACKETS = re.compile(r"\s*\((?=[^()]*(?:[\"“”]|(?:CSE|TSX|TSX-?V|OTC\w*|ASX|NYSE|Nasdaq|NASDAQ|AIM|LSE|Frankfurt|FSE|WKN|ISIN)"
                       r"\s*:))[^()]*\)")


def tidy(t: str) -> str:
    """Drop datelines, ticker lists and ("the Company") definitions; "is pleased to announce" -> "announces"."""
    t = DATELINE.sub("", re.sub(r"\s+", " ", t).strip())
    t = _PLACE_DATE.sub("", t).lstrip(" -–—:/")
    t = _BRACKETS.sub("", t)
    t = re.sub(r"\b(?:is|are) (?:very )?(?:pleased|proud|excited) to (announce|report|provide)\b", r"\1s", t)
    return re.sub(r"\s+([,.;:])", r"\1", t).strip()


# London Stock Exchange links carry only the ticker. Add names here to show them on those cards.
LSE_NAMES = {"ARK": "Arkle Resources"}


def clean_summary(summary: str, limit: int) -> str:
    """A tidier copy of a cluttered press-release summary, or "" if it needs no change."""
    if not CLUTTER.search(summary) and not DATELINE.search(summary):
        return ""
    t = tidy(summary)
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


class RateLimited(Exception):
    pass


def _check(r):
    if r.status_code in (429, 503):
        raise RateLimited()
    r.raise_for_status()
    return r


def real_url(gn_url: str, session, timeout: int) -> str:
    art_id = urllib.parse.urlsplit(gn_url).path.rsplit("/", 1)[-1]
    page = _check(session.get("https://news.google.com/rss/articles/" + art_id, timeout=timeout)).text
    node = BeautifulSoup(page, "html.parser").select_one("[data-n-a-sg][data-n-a-ts]")
    if node is None:
        raise ValueError("Google News page layout changed")
    inner = ["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None,
                             0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
             art_id, int(node["data-n-a-ts"]), node["data-n-a-sg"]]
    body = {"f.req": json.dumps([[["Fbv4je", json.dumps(inner), None, "generic"]]])}
    text = _check(session.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                               data=body, timeout=timeout)).text
    m = re.search(r'\[\\"garturlres\\",\s*\\"(.*?)\\"', text)
    if not m:
        raise ValueError("could not read the publisher link")
    return json.loads('"' + json.loads('"' + m.group(1) + '"') + '"')


def company_from_url(url: str) -> str:
    """Investegate links name the company; London Stock Exchange links carry its ticker."""
    m = re.search(r"londonstockexchange\.com/(?:[a-z]{2}/)?(?:news-article|news/article)/([A-Za-z0-9.]{2,6})/", url)
    if m:
        tk = m.group(1).rstrip(".").upper()
        return f"{LSE_NAMES[tk]} (LSE: {tk})" if tk in LSE_NAMES else f"LSE: {tk}"
    m = re.search(r"investegate\.co\.uk/announcement/[^/]+/([a-z0-9\-]+?)--([a-z0-9.]+)/", url, re.I)
    if not m:
        return ""
    return f"{m.group(1).replace('-', ' ').title()} ({m.group(2).upper()})"


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


# Google News shortens long wire headlines mid-title ("... at Cape"); the publisher link it
# wraps usually keeps the full headline in its URL slug. Rebuild the missing end only when
# the headline is an exact prefix of the slug, so a shortened or unrelated link is ignored.
_SMALL_WORDS = set("a an the and but or nor for so yet as at by in of on per to up via with from into over after amid".split())
_ACRONYMS = {
    "ai": "AI", "ev": "EV", "evs": "EVs", "mw": "MW", "gw": "GW", "kw": "KW", "kwh": "kWh",
    "mwh": "MWh", "gwh": "GWh", "mmbtu": "MMBtu", "mmtpa": "MMtpa", "mtpa": "Mtpa", "bess": "BESS",
    "hdpe": "HDPE", "lng": "LNG", "lpg": "LPG", "ccs": "CCS", "ccus": "CCUS", "co2": "CO2",
    "rng": "RNG", "smr": "SMR", "smrs": "SMRs", "mmr": "MMR", "pv": "PV", "csp": "CSP", "ppa": "PPA",
    "ppas": "PPAs", "vpp": "VPP", "der": "DER", "ders": "DERs", "ems": "EMS", "scada": "SCADA",
    "it": "IT", "ot": "OT", "ceo": "CEO", "cfo": "CFO", "coo": "COO", "cto": "CTO", "sec": "SEC",
    "ftc": "FTC", "doe": "DOE", "epa": "EPA", "ferc": "FERC", "nrc": "NRC", "eia": "EIA", "iea": "IEA",
    "opec": "OPEC", "nyse": "NYSE", "nasdaq": "NASDAQ", "tsx": "TSX", "tsxv": "TSXV", "lse": "LSE",
    "asx": "ASX", "jse": "JSE", "ercot": "ERCOT", "pjm": "PJM", "miso": "MISO", "caiso": "CAISO",
    "iso": "ISO", "rto": "RTO", "puc": "PUC", "psc": "PSC", "epc": "EPC", "irr": "IRR", "npv": "NPV",
    "cagr": "CAGR", "ebitda": "EBITDA", "eps": "EPS", "etf": "ETF", "ipo": "IPO", "spac": "SPAC",
    "llc": "LLC", "lp": "LP", "plc": "PLC", "us": "US", "uk": "UK", "eu": "EU", "usd": "USD",
    "aud": "AUD", "cad": "CAD", "eur": "EUR", "gbp": "GBP", "nzd": "NZD", "jpy": "JPY", "cny": "CNY",
    "cueq": "CuEq", "au": "Au", "ag": "Ag", "cu": "Cu", "zn": "Zn", "pb": "Pb", "mo": "Mo",
    "u3o8": "U3O8", "ni": "NI", "ppb": "ppb", "ppm": "ppm", "km": "km", "kg": "kg", "pdu": "PDU",
    "pdus": "PDUs", "bfa": "BFA", "nxp": "NXP", "abb": "ABB", "sk": "SK",
}
# Words that are complete when a publisher cuts a slug at its URL length limit.
_SHORT_WORDS = set(_ACRONYMS) | set("""a an and are as at be by do for from gas get has have how in into is it its
key last low new next oil old one our out pay per plan put set the top two up use via was who why will with
year your deal loan fund cash debt rate cost grid coal wind gold mine data tech firm role week time best more
most high case code drop edge face fact fail fair fall farm fast file fill find fine fire five flat flow food
form four free fuel full gain game gate gear give goal goes gone good grow gulf half hall hand hard harm head
hear heat held help here high hill hire hold hole home hope host hour huge idea inch info iron item join jump
just keep kept kick kind king lack lake land lane late lead left less life lift like line link list live load
long look loss lost made mail main make many mark mass plant power solar water clean energy share stock market
group index fund trust corp inc ltd plc llc lp ag sa nv asa""".split())


def _slug_core(url: str) -> str:
    """The headline-bearing part of a publisher link, without ids, dates and extensions."""
    try:
        path = urllib.parse.urlsplit(url or "").path
    except Exception:
        return ""
    seg = urllib.parse.unquote(path.rstrip("/").rsplit("/", 1)[-1])
    seg = re.sub(r"\.(?:html?|php|aspx?|shtml|iframe)$", "", seg, flags=re.I)
    seg = re.sub(r",[a-z]{0,2}\d{5,}$", "", seg, flags=re.I)                       # Cision: ...,c4438248
    seg = re.sub(r"-\d{1,2}-(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)-\d{4}-\d+-article$",
                 "", seg, flags=re.I)                                              # Rigzone: -28-dec-2026-185409-article
    seg = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", seg)                                  # Mining Weekly: -2026-12-14
    seg = re.sub(r"-(?=[a-f0-9]*\d)[a-f0-9]{6,}$", "", seg, flags=re.I)            # MFN: -d48ddcaa
    seg = re.sub(r"-\d{5,}$", "", seg)                                             # Newswire ids
    seg = re.sub(r"-(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]{7,}$", "", seg, flags=re.I)  # Market Index
    return seg


def _cap_style(title: str) -> str:
    letters = [c for c in title if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) / len(letters) >= 0.8:
        return "upper"
    words = re.findall(r"[A-Za-z][A-Za-z'’.-]*", title)
    significant = [w for w in words if w.lower().strip("'’.-") not in _SMALL_WORDS]
    if len(significant) >= 2 and sum(w[0].isupper() for w in significant) / len(significant) >= 0.6:
        return "title"
    return "sentence"


def _case_word(w: str, style: str) -> str:
    if style == "upper":
        return w.upper()
    lw = w.lower()
    if lw in _ACRONYMS:
        return _ACRONYMS[lw]
    if style == "title":
        return lw if lw in _SMALL_WORDS else w[:1].upper() + w[1:].lower()
    return lw


def _number(tokens: list, i: int):
    """Rebuild a decimal or year range that the slug split with hyphens."""
    w = tokens[i]
    if i + 1 < len(tokens) and tokens[i + 1].isdigit():
        a, b = w, tokens[i + 1]
        if len(a) == 4 and len(b) == 4 and a[:2] in ("19", "20") and b[:2] in ("19", "20"):
            return f"{a}-{b}", i + 2
        if len(b) <= 2:
            return f"{a}.{b}", i + 2
    return w, i + 1


def _format_tail(tokens: list, style: str) -> str:
    out, i, n = [], 0, len(tokens)
    while i < n:
        w = tokens[i]
        lw = w.lower()
        if lw == "u" and i + 1 < n and tokens[i + 1].lower() in ("s", "k"):
            out.append("U.S." if tokens[i + 1].lower() == "s" else "U.K.")
            i += 2
            continue
        if lw == "ni" and i + 2 < n and tokens[i + 1] == "43" and tokens[i + 2] == "101":
            out.append("NI 43-101")
            i += 3
            continue
        if lw == "g" and i + 1 < n and tokens[i + 1].lower() == "t":
            out.append("G/T" if style == "upper" else "g/t")
            i += 2
            continue
        if lw == "s" and out:            # slug renders "Power's" as power-s
            out[-1] += "'S" if style == "upper" else "'s"
            i += 1
            continue
        if lw == "us" and i + 1 < n and tokens[i + 1].isdigit():
            num, j = _number(tokens, i + 1)
            if j < n and tokens[j].lower() in ("million", "billion", "trillion", "thousand", "mn", "bn"):
                out.append("US$" + num)
                i = j
                continue
        if w.isdigit():
            num, i = _number(tokens, i)
            out.append(num)
            continue
        m = re.fullmatch(r"(\d+)([a-zA-Z])", w)
        if m:                            # 45x -> 45X, 48v -> 48V
            out.append(m.group(1) + m.group(2).upper())
        else:
            out.append(_case_word(w, style))
        i += 1
    return " ".join(out)


def expand_title(title: str, url: str) -> str:
    """Restore a headline Google News cut short, using the publisher link's slug."""
    core = _slug_core(url)
    tokens = [w for w in re.split(r"[-_]+", core) if w]
    if not tokens:
        return title
    # GlobeNewswire cuts its slugs at 180 characters; drop a half-written final word.
    if len(core) >= 180 and len(tokens[-1]) <= 4 and tokens[-1].lower() not in _SHORT_WORDS \
            and not tokens[-1].isdigit():
        tokens.pop()
        while tokens and tokens[-1].isdigit():
            tokens.pop()
    key = _key(title)
    if len(key) < 12:
        return title
    acc, cut = "", None
    for j, w in enumerate(tokens):
        acc += _key(w)
        if len(acc) >= len(key):
            if acc == key:
                cut = j + 1
            break
    if cut is None or cut >= len(tokens):
        return title
    tail = tokens[cut:]
    if not tail or all(t.isdigit() for t in tail):
        return title
    for w in tail:
        if w.lower() in ("article", "iframe", "amp") or (w.isdigit() and len(w) >= 5):
            return title
        if len(w) >= 7 and any(c.isdigit() for c in w) and any(c.isalpha() for c in w):
            return title
    tail_text = _format_tail(tail, _cap_style(title))
    return f"{title.rstrip()} {tail_text}" if tail_text else title


def describe(html: str, title: str, limit: int) -> str:
    soup = BeautifulSoup(html, "html.parser")
    meta = []
    for sel in ('meta[property="og:description"]', 'meta[name="description"]'):
        n = soup.select_one(sel)
        if n and n.get("content"):
            meta.append(n["content"])
    body = [p.get_text(" ", strip=True) for p in soup.select("p")[:40]]
    # a release's opening paragraph says the most; then the page's own description; then the article text
    lead = [t for t in body if re.search(r"Newswire|\bpleased to\b|\bannounce[sd]?\b|\btoday\b", t) and len(t) > 100]
    texts = lead[:2] + meta + [p.get_text(" ", strip=True) for p in soup.select("article p, main p")[:12]]
    texts.sort(key=lambda t: t.rstrip().endswith(("...", "…")))      # cut-off descriptions last
    for t in texts:
        t = tidy(t)
        # skip short lines, repeats of the headline and cookie / sign-up boilerplate
        if len(t) < 60 or _key(t).startswith(_key(title)) and len(t) < len(title) + 40:
            continue
        if BOILER.search(t):
            continue
        return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"
    return ""


def add_previews(items: list, settings: dict, session=None, pause: float = 2.0) -> int:
    """Fill item["preview"] for the newest headlines that have none. Returns how many were added."""
    budget = settings.get("preview_per_run", 10)
    if session is None:
        session = requests.Session()
        session.headers["User-Agent"] = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
    for i in items:       # redo previews saved before gate text was recognised
        if BOILER.search(i.get("preview", "")) or CLUTTER.search(i.get("preview", "")):
            del i["preview"]
            i["preview_redo"] = True
    for i in items:       # fill blanks from saved links, without fetching anything again
        if i.get("preview_url") and "news.google.com" in i.get("url", ""):
            i["title"] = expand_title(i["title"], i["preview_url"])
        if i.get("preview_url") and (not i.get("preview") or i["preview"].startswith("LSE: ")):
            company = company_from_url(i["preview_url"])
            if company:
                i["preview"] = company
    todo = [i for i in items if "news.google.com" in i.get("url", "") and not i.get("summary")
            and "preview" not in i and i.get("preview_fails", 0) < 3 and i.get("publisher") not in SKIP]
    todo = sorted(todo, key=lambda i: not i.get("preview_redo"))[:budget]     # cluttered ones first
    added, start = 0, time.time()
    for it in todo:
        if time.time() - start > 90:
            break
        try:
            url = real_url(it["url"], session, 10)
            company = company_from_url(url)
            it["preview_url"] = url           # publisher link, for checking a bad preview
            it["title"] = expand_title(it["title"], url)
            text = ""
            try:
                # the London Stock Exchange shows a legal notice instead of the announcement: do not read it
                if "londonstockexchange.com" in url:
                    raise requests.RequestException()
                r = session.get(url, timeout=10)
                if r.ok and "html" in r.headers.get("content-type", ""):
                    text = describe(r.text[:600000], it["title"], settings.get("summary_chars", 240))
            except requests.RequestException:
                pass
            it["preview"] = " · ".join(x for x in (company, text) if x)
            it.pop("preview_redo", None)
            added += bool(it["preview"])
        except RateLimited:
            print("previews: Google News asked us to slow down; stopping until the next run")
            break
        except Exception as ex:
            it["preview_fails"] = it.get("preview_fails", 0) + 1     # give up after 3 runs
            print(f"previews: {type(ex).__name__}: {str(ex)[:100]}")
        time.sleep(pause)
    return added
