# News Signal: Energy headline aggregator


A free, self-running headline feed for **oil & gas, power & utilities, mining & metals and energy-transition** news. It collects from press-release wires (PR Newswire, GlobeNewswire, Business Wire, company IR pages) and from major outlets (Reuters, Bloomberg, WSJ, Financial Times, New York Times). Each headline is tagged by **sector**, **sub-sector** and **topic** (M&A, Capital Markets, Earnings, Other), and everything is shown on a website that works on phones and desktops.

It runs entirely on free GitHub features:

| Piece | What it does | Cost |
|---|---|---|
| **GitHub Actions** (scheduled workflow) | Collects headlines every 30 minutes | Free and unlimited for public repositories |
| **GitHub Pages** | Hosts the website at `https://<you>.github.io/<repo>/` | Free |
| **`data` branch** | Stores the last 30 days of headlines as one JSON file, overwritten on every run so the repo never grows | Free |

No servers, databases, API keys or paid tiers are needed, and nothing depends on Claude or Anthropic.

---

## Setup (about 5 minutes)

1. **Create a new _public_ repository** on GitHub, e.g. `news-signal`. The repo must be public: Actions minutes are unlimited for public repos, and Pages on a private repo requires a paid plan.
2. **Upload these files.** Unzip the package, open the empty repo, choose **Add file → Upload files**, and drag in everything, including the `.github` folder. If your browser hides dot-folders, use GitHub Desktop or `git push`:
   ```bash
   cd news-signal
   git init -b main && git add -A && git commit -m "News Signal"
   git remote add origin https://github.com/<you>/news-signal.git
   git push -u origin main
   ```
3. **Turn on Pages:** **Settings → Pages → Build and deployment → Source: _GitHub Actions_.**
4. **Run it once:** **Actions** tab → *Collect headlines & publish site* → **Run workflow**. If prompted, click "I understand my workflows, go ahead and enable them" first.
5. After about a minute, open `https://<you>.github.io/news-signal/`. The run summary also shows the link.

**On your phone:** open the link, then use **Share → Add to Home Screen** (iPhone) or **⋮ → Add to Home screen** (Android). It opens full-screen like an app.

---

## Using the site

- **Date:** 24h · 3d · 7d · All · Custom range
- **Topic bar:** one tap for M&A, Capital Markets, Earnings or Other
- **Filters panel:** sector and sub-sector, topic and sub-topic (e.g. *Equity Raise*, *Debt Raise*, *Dividends & Buybacks*, *Guidance*), and source. The counts update as you filter.
- **Search:**
  - `lithium offtake`: every word must appear
  - `"senior notes"`: exact phrase
  - `-guidance`: exclude a word
  - `#lng`, `#nuclear`, `#equity`, `#ma`: match a tag
  - `$XOM` or `NYSE:XOM`: match a ticker
  - `@reuters`: match a source
- **Tap any tag** on a headline to filter by it.
- **Copy link to this view** shares the exact filters and search. They are saved in the URL.
- The status pill at the top right opens **Sources**, which shows whether each feed worked on the last run and how many headlines it added.

---

## Adding or changing sources

Edit `config/sources.yaml`. You can do this on github.com or in the GitHub mobile app: open the file, click the ✏️ pencil, then commit. The workflow reruns automatically.

```yaml
  - id: devon_ir                 # unique id
    name: Devon Energy           # shown as the source
    group: Company IR            # Press Release Wire | News Outlet | Company IR
    type: rss                    # rss | google_news | html
    url: https://.../rss         # the company's press-release RSS feed
    require_match: false         # false = keep every item; true = keep only energy-related items
    default_sector: oil_gas/upstream
```

- **Company IR pages:** most IR sites (Q4, Notified/GlobeNewswire, GCS) have an RSS link on the press-release page. Paste it as `type: rss`.
- **No RSS?** Use `type: google_news` with a query such as `site:investors.example.com` or `"Example Corp" announces`, or `type: html` with CSS selectors. There is an example at the bottom of the file.
- **Reuters and Business Wire** have no open public RSS, so they come through Google News searches pinned to their domains (`site:reuters.com …`). The links go through Google News to the original article.
- **Paywalls:** Bloomberg, WSJ, FT and NYT headlines link to the original article, so you need your own subscription to read the full story.

## Regional coverage

| Region | How it is covered |
|---|---|
| US | PR Newswire, Business Wire, GlobeNewswire, ACCESS Newswire; Reuters, Bloomberg, WSJ, FT, NYT, CNBC, Barron's, Forbes |
| Canada | Canada Newswire (newswire.ca), GlobeNewswire |
| UK & Europe | UK RNS via Investegate / LSE, Proactive Investors, Cision News, MFN (Nordics), Oslo NewsWeb |
| Asia-Pacific | ASX announcements via Market Index / Stockhead / Proactive AU, Nikkei Asia, Economic Times, Business Times, SCMP |
| Latin America | BNamericas, plus a Google News deals search |
| Middle East & Africa | Zawya, Mining Weekly / Engineering News, plus a Google News deals search |
| Global trade press | Mining Technology, International Mining, Utility Dive, Rigzone, Offshore Energy / Upstream / Energy Voice |

RNS, ASX and Nordic exchange filings have no free public feeds, so they come through Google News searches pinned to the sites that republish them. Regional searches run hourly (`interval_minutes: 60`) and secondary outlet searches every 30 minutes, to keep the number of Google News requests per run reasonable.

## Self-learning company watchlist

Headlines like "Advantage Announces Intention to Defease Convertible Debentures" contain no energy words. The collector now learns companies automatically:

1. When a press release is clearly energy or mining news (it came from an energy-category feed, or matched a sector rule), every company written as **"Name (EXCHANGE: TICKER)"** is remembered, e.g. "Advantage Energy Ltd. (TSX: AAV)" becomes *Advantage Energy* · *TSX:AAV*, tagged with the release's sub-sector.
2. If the headline starts with the company's first word plus a press-release verb ("Advantage Announces…"), that short name is learned too. It only ever matches at the start of a headline followed by such a verb, so "Competitive Advantage…" does not match.
3. Later headlines that name a learned company, short name or ticker are kept and tagged, even from Google News searches with no summary.

The list lives in `learned_companies.json` on the `data` branch, and you can view it at `https://<you>.github.io/<repo>/learned_companies.json`. The **Sources** panel shows how many companies are known, the most recently learned ones, and how many headlines were kept only because of learning. Companies not seen in energy releases for a year are forgotten (`learned_keep_days`). If the learner picks up a wrong name, add it to `learned_blocklist` in `config/settings.yaml`. `config/companies.yaml` stays as the hand-curated list and always takes priority.

## Tuning sectors, topics and companies

- `config/taxonomy.yaml`: keyword rules for every sector, sub-sector, topic and sub-topic. A trailing `*` matches word endings (`refiner*`). Use `exclude:` to block false hits (e.g. `data mining`).
- `config/companies.yaml`: a watchlist of about 490 energy and mining company names. Headlines like "ConocoPhillips Reports Q3 Results" contain no sector words, so this list is what tags and keeps them. **Add your coverage universe here.**
- `config/settings.yaml`: `retention_days` (default 30), the max stored headlines, and `exclude_patterns`, which filters out market-research spam such as "Market Size to Reach…, CAGR".

All stored headlines are re-tagged with the current rules on every run, so rule changes also apply to older items.

---

## How it works

```
every 30 min ─► GitHub Action
                 ├─ restore data/headlines.json from the `data` branch
                 ├─ scripts/fetch.py
                 │    fetch all enabled sources in parallel (one bad feed never stops the run)
                 │    clean + de-duplicate (same URL or same headline; direct feeds win over Google News)
                 │    tag sectors / sub-sectors / topics / tickers
                 │    drop items older than retention_days
                 ├─ force-push the JSON to the `data` branch (one commit, so no history build-up)
                 └─ deploy site/ + JSON to GitHub Pages
phone / browser ─► static site (site/index.html, app.js) loads headlines.json; filtering and search run in the browser
```

Storage stays small: 30 days is typically 2–8 MB of JSON, which GitHub Pages compresses to about a quarter of that for download.

## Free-tier notes

- **Unlimited Actions minutes** apply to public repos. Each run takes about 1 minute.
- **Schedules can run late:** GitHub may start scheduled runs 5–15 minutes late when it is busy.
- **Inactive-repo pause:** GitHub pauses schedules in repos with no activity for 60 days. The last step of the workflow re-enables itself to prevent this. If GitHub ever emails you that the workflow was disabled, open the Actions tab and click **Enable workflow**.
- **Blocked feeds:** a few publishers occasionally block requests from cloud servers. If a feed stays red in the Sources panel, replace it with a `google_news` query for the same site.

## Test locally (optional)

```bash
pip install -r requirements.txt
python tests/test_fetch.py                 # offline test with sample feeds
python scripts/fetch.py                    # real run → data/headlines.json
cp data/*.json site/ && python -m http.server -d site 8000   # open http://localhost:8000
```

## Files

```
.github/workflows/collect.yml   schedule, data storage, Pages deploy
config/sources.yaml             feeds (add sources here)
config/taxonomy.yaml            sector / topic keyword rules
config/companies.yaml           hand-curated company → sub-sector watchlist
config/settings.yaml            retention, limits, spam filters
scripts/fetch.py                collector + tagger
scripts/learning.py             self-learning company watchlist
site/                           the website (index.html, app.js, style.css, icons)
tests/                          offline test + sample feeds
```
