# rueckruf-alarm

Unofficial bot that mirrors food warnings from [lebensmittelwarnung.de](https://www.lebensmittelwarnung.de) to Instagram ([@rueckruf.alarm](https://www.instagram.com/rueckruf.alarm/)).

> Not affiliated with the BVL or the federal states. The original notice on lebensmittelwarnung.de is always authoritative.

## What it does

Every 10 minutes, GitHub Actions:

1. Fetches the latest warnings from the official [RSS feed](https://www.lebensmittelwarnung.de/___LMW-Redaktion/RSSNewsfeed/rssnewsfeed_node.html) of lebensmittelwarnung.de (the bund.dev API stopped updating in Aug 2026). Only notices from the last 7 days are posted automatically.
2. For each new warning, renders:
   - **Product image**: photo with a `RÃœCKRUF â€“ <manufacturer>` header
   - **Info card**: product, manufacturer, reason, affected states, date
   - **Story**: 1080Ã—1920, with a "tap profile" call to action
3. Commits the images to this repo, so Instagram can download them.
4. Publishes a **carousel post** (product image + info card) and a **Story** through the Instagram Graph API.
5. Saves which warnings were posted (`posted.json`, `published.json`).

### Product photo sources (in order)

| # | Source | Note |
|---|--------|------|
| 1 | `overrides/<id>.jpg` | optional, manual |
| 2 | Official photo (API / warning page) | the site's dummy image is ignored |
| 3 | [Open Food Facts](https://openfoodfacts.org) by barcode | credited in the caption (CC BY-SA) |
| 4 | Web image search (DuckDuckGo) | labeled **Symbolbild**, with a note in the caption |
| 5 | Placeholder with warning sign | if nothing is found |

### Hashtags

Base tags, plus tags derived from keywords (hazard, product group, retailer), the manufacturer and the affected states. Rules are in `TAG_RULES` in `bot.py`.

## Files

| File | Purpose |
|------|---------|
| `bot.py` | the whole bot |
| `.github/workflows/post.yml` | schedule (every 10 min) + manual backfill |
| `posted.json` | warning IDs to skip (incl. everything marked by `init`) |
| `published.json` | warning ID â†’ Instagram media ID of every published post |
| `images/` | rendered images (committed by the bot) |
| `overrides/` | optional manual product photos |
| `fonts/` | Roboto (Bold/Regular) |

## Setup

Repository secrets (**Settings â†’ Secrets and variables â†’ Actions**):

| Secret | Value |
|--------|-------|
| `IG_TOKEN` | Instagram Graph API access token (`EAAâ€¦`) with `instagram_basic` + `instagram_content_publish` |
| `IG_USER_ID` | Instagram account ID |

Also required: **Settings â†’ Actions â†’ General â†’ Workflow permissions â†’ Read and write**. The repo must be **public** (Instagram downloads the images from it).

## Usage

### Automatic
Nothing to do. New warnings are posted within ~10â€“25 minutes (GitHub may delay scheduled runs).

### Backfill (post existing warnings)
**Actions â†’ post-warnings â†’ Run workflow**, enter a number N for `backfill`.

- Posts the newest N warnings, oldest first (newest ends up on top of the feed).
- 25 posts per run max, 1 minute apart (a run of 20 takes ~25 min).
- Stories only for the 3 newest (`BACKFILL_STORIES`).
- Already published warnings (`published.json`) are never posted twice.

### Re-post a warning
Delete the post on Instagram, remove its ID from `published.json`, run a backfill.

### Local commands
```bash
pip install -r requirements.txt
python bot.py inspect   # show raw JSON + detected images/hashtags of the newest warning
python bot.py render    # render images for new warnings into images/ (no posting)
python bot.py init      # mark all current warnings as already seen
```
Use `BACKFILL=N` (env var) with `render` to preview a backfill.

> Pull before editing locally (`git pull --rebase`): the bot commits to this repo on every run.

## Limits

- Instagram: max. 50 API posts per 24 h (posts and Stories count). The bot checks the quota and continues in later runs.
- The API can't add music, link stickers or Story highlights.
- Web image search may occasionally fail or find a similar (not identical) product; these images are marked as *Symbolbild*.
