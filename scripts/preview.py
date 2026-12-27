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
                    r"for personal use|terms of use|disclaimer|is pleased to provide", re.I)
# Wire datelines ("TORONTO, ON / ACCESS Newswire / December 26, 2026 /") use up the preview space.
DATELINE = re.compile(r"^.{0,80}?/\s*(?:ACCESS ?Newswire|ACCESSWIRE|CNW|PRNewswire|GLOBE NEWSWIRE)\s*/(?:[^/]{0,40}\d{4}\s*/)?\s*", re.I)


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
    m = re.search(r"londonstockexchange\.com/news-article/([A-Z0-9.]{2,6})/", url)
    if m:
        return f"LSE: {m.group(1).rstrip('.')}"
    m = re.search(r"investegate\.co\.uk/announcement/[^/]+/([a-z0-9\-]+?)--([a-z0-9.]+)/", url, re.I)
    if not m:
        return ""
    return f"{m.group(1).replace('-', ' ').title()} ({m.group(2).upper()})"


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def describe(html: str, title: str, limit: int) -> str:
    soup = BeautifulSoup(html, "html.parser")
    texts = []
    for sel in ('meta[property="og:description"]', 'meta[name="description"]'):
        n = soup.select_one(sel)
        if n and n.get("content"):
            texts.append(n["content"])
    texts += [p.get_text(" ", strip=True) for p in soup.select("article p, main p")[:12]]
    for t in texts:
        t = DATELINE.sub("", re.sub(r"\s+", " ", t).strip())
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
        if BOILER.search(i.get("preview", "")):
            del i["preview"]
    todo = [i for i in items if "news.google.com" in i.get("url", "") and not i.get("summary")
            and "preview" not in i and i.get("preview_fails", 0) < 3 and i.get("publisher") not in SKIP][:budget]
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
            added += bool(it["preview"])
        except RateLimited:
            print("previews: Google News asked us to slow down; stopping until the next run")
            break
        except Exception as ex:
            it["preview_fails"] = it.get("preview_fails", 0) + 1     # give up after 3 runs
            print(f"previews: {type(ex).__name__}: {str(ex)[:100]}")
        time.sleep(pause)
    return added
