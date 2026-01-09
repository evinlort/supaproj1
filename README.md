# amazon-deals-affiliate

Daily Amazon deals scraper that renders a static page and publishes it to GitHub Pages.

## What it does
- Tries Today's Deals first (no browser, low request count)
- Falls back to search pages with a percent-off filter
- Normalizes product URLs and adds `tag=<AFFILIATE_TAG>`
- Renders `docs/index.html` via Jinja2 (`template.html`)
- Saves `docs/data.json` for debugging
- Caches the last successful payload in `last_success.json`

## Configuration (environment variables)
Required:
- `AFFILIATE_TAG` - your Amazon affiliate tag

Optional (defaults shown):
- `AMAZON_DOMAIN` = `amazon.com`
- `MAX_ITEMS` = `30`
- `PCT_OFF_MIN` = `50`
- `SEARCH_TERMS` = `electronics,books,home`
- `USER_AGENT` = a recent Chrome UA

## Local run
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
AFFILIATE_TAG=yourtag-20 python scraper.py
```
Output goes to `docs/index.html` and `docs/data.json`.

## GitHub Actions
1. Add `AFFILIATE_TAG` as a repository secret.
2. (Optional) Set repository variables for other config values.
3. Enable GitHub Pages: Settings -> Pages -> Source: `gh-pages` / root.

Schedule is defined in `.github/workflows/scrape.yml`:
- Change the `cron` string to adjust run time.

## Failure behavior
If no data is collected, the script does **not** overwrite the page with an empty list.
It re-renders from `last_success.json` if available and exits with a non-zero code.
Because the workflow only deploys on success, GitHub Pages keeps the last good build.

## Assumptions and selector maintenance
Amazon markup changes frequently. The scraper uses conservative selectors:
- Deals page parsing: `parse_deals_page()` in `scraper.py`
- Search page parsing: `parse_search_page()` in `scraper.py`
- Card extraction logic: `build_item_from_card()` and `extract_*_from_card()`

If the page layout changes, update those selectors and re-run locally.
Discount filter IDs are mapped in `DISCOUNT_FILTERS` and may differ by region.
