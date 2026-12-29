"""Offline test: runs the collector against local sample feeds.  python tests/test_fetch.py"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fetch  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
SOURCES = {"sources": [
    {"id": "wire", "name": "PR Newswire", "group": "Press Release Wire", "type": "rss",
     "url": f"file://{FIX/'wire.xml'}", "require_match": False, "default_sector": "transition/general"},
    {"id": "outlet", "name": "New York Times", "group": "News Outlet", "type": "rss",
     "url": f"file://{FIX/'outlet.xml'}", "require_match": True},
    {"id": "gn", "name": "Reuters", "group": "News Outlet", "type": "rss",  # parsed like google_news below
     "url": f"file://{FIX/'gnews.xml'}", "require_match": True},
]}

real_load = fetch.load_yaml
fetch.load_yaml = lambda n: SOURCES if n == "sources.yaml" else real_load(n)
fetch.utcnow = lambda: fetch.dt.datetime(2026, 12, 14, 13, 0, tzinfo=fetch.dt.timezone.utc)

# treat the 'gn' fixture as a google_news feed (title suffix stripping) without a network call
orig_fetch_feed = fetch.fetch_feed
def fake_fetch_feed(src, settings):
    if src["id"] == "gn":
        return _gn(src, settings)
    return orig_fetch_feed(src, settings)
def _gn(src, settings):
    s = dict(src); s["type"] = "google_news"
    real_url = fetch.google_news_url
    fetch.google_news_url = lambda *_: src["url"]
    try:
        return orig_fetch_feed(s, settings)
    finally:
        fetch.google_news_url = real_url
fetch.fetch_feed = fake_fetch_feed

with tempfile.TemporaryDirectory() as tmp:
    fetch.DATA = Path(tmp)
    for run in (1, 2):  # second run proves merging / no duplicates
        fetch.main()
    data = json.loads((Path(tmp) / "headlines.json").read_text())
    items = {i["title"]: i for i in data["items"]}
    for t, i in items.items():
        print(f"- {t[:60]:<60} | {','.join(i['subsectors'])} | {','.join(i['subtopics'])} | {i['topics']} | {i['tickers']}")

    def check(cond, msg):
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            check.failed = True
    check.failed = False

    check(len(data["items"]) == len(items), "no duplicate titles")
    check("Old headline from two months ago about oil" not in items, "retention drops old items")
    check(not any("Market Size" in t for t in items), "market-research spam excluded")
    check("Wells Fargo Profit Rises on Fee Income" not in items, "Wells Fargo not treated as oil wells")
    check("Silver Lake Agrees to Take Software Maker Private" not in items, "Silver Lake not treated as silver")
    check("Monster Beverage Launches New Energy Drink Line" not in items, "energy drinks excluded")
    pr = items["Permian Resources to Acquire Delaware Basin Assets for $1.2 Billion"]
    check(pr["source"] == "wire", "direct press release preferred over Google News duplicate")
    check("ma" in pr["topics"] and "oil_gas" in pr["sectors"], "M&A + oil & gas tagged")
    check("NYSE:PR" in pr["tickers"], "ticker extracted")
    nee = items["NextEra Energy Partners Prices $750 Million Senior Notes Offering"]
    check("capital_markets/debt" in nee["subtopics"], "debt raise tagged")
    mp = items["MP Materials Announces $500 Million Public Offering of Common Stock"]
    check("capital_markets/equity" in mp["subtopics"] and "mining/rare_earths" in mp["subsectors"], "equity raise + rare earths")
    b = items["Barrick Reports Third Quarter 2026 Results"]
    check("earnings" in b["topics"] and "mining/precious" in b["subsectors"], "earnings + precious metals")
    lng = items["Japan's JERA signs 20-year LNG deal with Venture Global"]
    check("oil_gas/natgas_lng" in lng["subsectors"], "LNG tagged, Google News suffix stripped")
    check("Oil Prices Jump as OPEC+ Extends Output Cuts" in items, "relevant outlet story kept")
    cop = items.get("ConocoPhillips Profit Tops Estimates")
    check(bool(cop) and "oil_gas/upstream" in cop["subsectors"] and "earnings" in cop["topics"], "company watchlist keeps company-only headline")
    check("Treasury Yields Climb 25 bp as Dow Slips" not in items, "'bp' / 'shell' lowercase not mistaken for BP / Shell")
    tt = fetch.parse_tickertech((Path(__file__).parent / "fixtures" / "tickertech.js").read_text())
    check(len(tt) == 4 and tt[0]["url"].startswith("https://www.rbcrichardsonbarr.com/IndustryResearch/News.aspx"),
          "TickerTech list parsed, links point at the RBC site")
    check(tt[0]["published"].isoformat().startswith("2026-12-15T14:00"), "TickerTech date: year from story id, Eastern time -> UTC")
    check("NYSE's" in tt[1]["title"] and "CO\u2082" in tt[2]["title"], "TickerTech escapes and entities decoded")
    _rel = fetch.parse_tickertech("document.write('12/16 - 8:00 AM\\n'); document.write('<a href=\"News.aspx?a=news&ticker=a&w=&story=202612bwire16161003r1.xml\">NOG Advances Portfolio</a>');")
    check(_rel and _rel[0]["url"].startswith("https://www.rbcrichardsonbarr.com/IndustryResearch/News.aspx"), "TickerTech relative links made absolute")
    import yaml as _y
    _clf = fetch.Classifier(_y.safe_load(open(fetch.CONFIG / "taxonomy.yaml")), _y.safe_load(open(fetch.CONFIG / "companies.yaml")))
    _co = lambda t, g="News Outlet", tk=(): fetch.is_company_news(_clf, t, "", g, list(tk))
    check(_co("Kinder Morgan raises dividend", "News Outlet") and _co("Chevron to buy rival, sources say"),
          "company flag: article naming a watchlist company")
    check(_co("Acme Resources Inc. Announces Drilling Results", "Press Release Wire"), "company flag: unlisted company's wire release")
    check(not _co("Crude Gives Back Ground Midweek as Inventories Build"), "company flag: macro headline is not company news")
    check(not _co("Oil falls as OPEC+ weighs output", "News Outlet") and _co("Oil falls", tk=["NYSE:XOM"]), "company flag: ticker counts, plain macro does not")
    check(_co("NOG Advances Portfolio Optimization with $406 Million of Divestitures") and
          fetch.is_company_news(_clf, "Director Declaration", "", "News Outlet", [], True),
          "company flag: ticker-style name (NOG) and company_feed sources")
    check(fetch.is_low_content("AFRICA ENERGY BANK") and fetch.is_low_content("BP Station Chesieres")
          and not fetch.is_low_content("BP profit jumps") and not fetch.is_low_content("Shell Corena S4 R 46"),
          "low-content rule: bare names dropped, short news headlines kept")
    check(fetch.expand_title(
              "Fervo Energy Hits Another Landmark Milestone at Cape",
              "https://www.globenewswire.com/news-release/2026/12/28/3427720/0/en/fervo-energy-hits-another-landmark-milestone-at-cape-station-declares-commercial-operation-of-geoblocks-2-and-3-ahead-of-schedule.html")
          == "Fervo Energy Hits Another Landmark Milestone at Cape Station Declares Commercial Operation of Geoblocks 2 and 3 Ahead of Schedule",
          "truncated Google News headline completed from the publisher link")
    check(fetch.expand_title(
              "US$32 Million in Strategic",
              "https://www.globenewswire.com/news-release/2026/12/24/3427194/0/en/us-32-million-in-strategic-investments-for-a-us-300-million-facility.html")
          == "US$32 Million in Strategic Investments for a US$300 Million Facility",
          "restored title keeps title case, decimals and US$ amounts")
    check(fetch.expand_title("Electric Royalties Closes Acquisition",
              "https://www.newswire.ca/fr/news-releases/electric-royalties-closes-acquisition-855514018.html")
          == "Electric Royalties Closes Acquisition" and
          fetch.expand_title("Perenco Allots Part of Onyx Gas",
              "https://www.rigzone.com/news/perenco_allots_part_of_onyx_gas-28-dec-2026-185409-article/")
          == "Perenco Allots Part of Onyx Gas",
          "complete titles with ids or dates in the link are left alone")
    _settings = _y.safe_load(open(fetch.CONFIG / "settings.yaml", encoding="utf-8"))
    _gx = fetch.re.compile("|".join(_settings.get("exclude_patterns") or []), fetch.re.I)
    _fclf = fetch.Classifier(_y.safe_load(open(fetch.CONFIG / "taxonomy.yaml", encoding="utf-8")),
                             _y.safe_load(open(fetch.CONFIG / "companies.yaml", encoding="utf-8")))
    def _non_energy_dropped(title):
        if _gx.search(title):
            return True
        return not _fclf.classify(title, "")[1]
    for _t in (
        "Start the New Year with Delicious Red Gold Canned Tomatoes from Europe in Qatar's Festive Recipes",
        "Kick Off the New Year with Delicious Red Gold Canned Tomatoes from Europe in Festive Recipes",
        "Kick Off the New Year with Delicious Red Gold Canned Tomatoes from Europe in Bahrain's Festive Recipes",
        "Photos With Geiko (Geisha) Haruha in Kanazawa, Ishikawa: A Winter Keepsake in Front of a Gold Folding Screen",
        "A New Standard of Comfort: Ford Territory Platinum Arrives to the Middle East",
        "Chinese hotpot chain Haidilao gives US$15 million in gold rewards to employees",
        "Goldco Study: Gold Tops Americans' Inflation Picks, but 9 in 10 Don't Own Any",
        "American Hartford Gold Welcomes Jeff Garrett as Senior Numismatist",
        "Gold House Labs Crosses $10M Deployment Goal in Backing the Next Generation of Asian Pacific Creatives",
        "Nvidia Struck Gold in China With Compliance Shortcuts and Workarounds",
        "Decision Notice - CIRO Hearing Panel issues Reasons for Decision in the matter of Jason Andrew Gold",
        "From Evergrande to Agile, PAG digs deep for gold in distressed property sector",
        "Silver Law Group Outlines Federal IRS Tax Rules Governing New York Personal Injury Settlements and Verdicts",
        "Freedom Financial Holdings and The Freedom Bank of Virginia Announce Retirement of H. Jason Gold as Chairman of the Board of Directors",
        "You can get Amex Platinum benefits for $0 as an authorized user. Here's what the $195 option adds",
    ):
        check(_non_energy_dropped(_t), "incidental-metal headline excluded: " + _t[:55])
    for _t in (
        "Barrick Gold Reports Third Quarter 2026 Results",
        "Equinox Gold launches phased expansion at Castle Mountain",
        "Gold Fields strikes gold at Gruyere expansion",
        "Northern Miner digs deep for gold in Nevada exploration push",
        "New Gold rewards shareholders with share buyback",
        "Barrick Gold names H. Jason Gold to board of directors",
        "U.S. Critical Gold Corp announces drilling results",
        "Toyota invests in Australian gold exploration project",
    ):
        check("mining/precious" in _fclf.classify(_t, "")[1] and not _gx.search(_t),
              "genuine precious-metals headline kept: " + _t[:55])
    sys.exit(1 if check.failed else 0)
