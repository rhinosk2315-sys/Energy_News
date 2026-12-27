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
