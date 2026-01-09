#!/usr/bin/env python3
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT_DIR = Path(__file__).resolve().parent
DOCS_DIR = ROOT_DIR / "docs"
TEMPLATE_PATH = ROOT_DIR / "template.html"
LAST_SUCCESS_PATH = ROOT_DIR / "last_success.json"
DATA_JSON_PATH = DOCS_DIR / "data.json"
INDEX_HTML_PATH = DOCS_DIR / "index.html"
NOJEKYLL_PATH = DOCS_DIR / ".nojekyll"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

DISCOUNT_FILTERS = {
    10: "2665399011",
    25: "2665400011",
    50: "2665401011",
    70: "2665402011",
}

BLOCKED_MARKERS = [
    "captcha",
    "robot check",
    "enter the characters you see",
    "type the characters you see",
    "sorry, we just need to make sure",
]


@dataclass(frozen=True)
class Price:
    amount: float
    currency: str
    raw: str

    def display(self) -> str:
        if self.currency:
            if len(self.currency) == 1:
                return f"{self.currency}{self.amount:.2f}"
            return f"{self.amount:.2f} {self.currency}"
        return self.raw


@dataclass(frozen=True)
class Item:
    title: str
    current_price: str
    old_price: Optional[str]
    discount_percent: Optional[int]
    product_url: str
    affiliate_url: str
    image_url: Optional[str]
    asin: Optional[str]
    source: str

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "current_price": self.current_price,
            "old_price": self.old_price,
            "discount_percent": self.discount_percent,
            "product_url": self.product_url,
            "affiliate_url": self.affiliate_url,
            "image_url": self.image_url,
            "asin": self.asin,
            "source": self.source,
        }


@dataclass(frozen=True)
class Config:
    affiliate_tag: str
    amazon_domain: str
    max_items: int
    pct_off_min: int
    search_terms: list[str]
    user_agent: str
    request_timeout: int
    max_retries: int
    backoff_factor: float
    request_delay: float


class FetchError(RuntimeError):
    pass


class BlockedError(FetchError):
    pass


class HttpClient:
    def __init__(self, config: Config) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": config.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Connection": "keep-alive",
                "DNT": "1",
            }
        )
        self.timeout = config.request_timeout
        self.max_retries = config.max_retries
        self.backoff_factor = config.backoff_factor
        self.request_delay = config.request_delay

    def get(self, url: str) -> str:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                response = self.session.get(url, timeout=self.timeout)
                if response.status_code >= 400:
                    raise FetchError(f"HTTP {response.status_code} for {url}")
                response.encoding = response.apparent_encoding
                text = response.text
                if is_blocked(text):
                    raise BlockedError("Blocked or captcha detected")
                if self.request_delay:
                    time.sleep(self.request_delay)
                return text
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < self.max_retries:
                    sleep_for = self.backoff_factor**attempt
                    logging.warning(
                        "Request failed (attempt %s/%s): %s. Backing off %.1fs",
                        attempt,
                        self.max_retries,
                        exc,
                        sleep_for,
                    )
                    time.sleep(sleep_for)
                else:
                    break
        raise FetchError(f"Failed to fetch {url}: {last_exc}")


def is_blocked(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in BLOCKED_MARKERS)


def load_config() -> Config:
    affiliate_tag = os.getenv("AFFILIATE_TAG", "").strip()
    if not affiliate_tag:
        raise ValueError("AFFILIATE_TAG is required")

    amazon_domain = (os.getenv("AMAZON_DOMAIN") or "amazon.com").strip()
    amazon_domain = amazon_domain.replace("https://", "").replace("http://", "")
    amazon_domain = amazon_domain.strip("/")

    max_items = parse_int_env("MAX_ITEMS", 30)
    pct_off_min = parse_int_env("PCT_OFF_MIN", 50)

    search_terms = (os.getenv("SEARCH_TERMS") or "electronics,books,home").split(",")
    search_terms = [term.strip() for term in search_terms if term.strip()]

    user_agent = os.getenv("USER_AGENT") or DEFAULT_USER_AGENT

    return Config(
        affiliate_tag=affiliate_tag,
        amazon_domain=amazon_domain,
        max_items=max_items,
        pct_off_min=pct_off_min,
        search_terms=search_terms,
        user_agent=user_agent,
        request_timeout=15,
        max_retries=3,
        backoff_factor=1.8,
        request_delay=0.7,
    )


def parse_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {name}: {value}") from exc


def normalize_product_url(url: str, domain: str) -> str:
    if url.startswith("//"):
        url = f"https:{url}"
    if url.startswith("/"):
        url = urljoin(f"https://{domain}", url)
    parsed = urlparse(url)
    if not parsed.scheme:
        url = urljoin(f"https://{domain}", url)
        parsed = urlparse(url)

    asin = extract_asin(parsed.path)
    if asin:
        return f"https://{domain}/dp/{asin}"
    return url


def extract_asin(text: str | None) -> Optional[str]:
    if not text:
        return None
    match = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})", text)
    if match:
        return match.group(1)
    match = re.search(r"\b([A-Z0-9]{10})\b", text)
    if match:
        return match.group(1)
    return None


def add_affiliate_tag(url: str, tag: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    query["tag"] = [tag]
    new_query = urlencode(query, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def parse_price(text: str) -> Optional[Price]:
    if not text:
        return None
    cleaned = text.replace("\xa0", " ").strip()
    cleaned = cleaned.replace("\n", " ").replace("\t", " ")
    cleaned = re.sub(r"\s+", " ", cleaned)

    symbol_match = re.search(r"([€£$¥])\s*([0-9][0-9.,]*)", cleaned)
    if symbol_match:
        currency = symbol_match.group(1)
        number = symbol_match.group(2)
        amount = parse_number(number)
        if amount is not None:
            return Price(amount=amount, currency=currency, raw=cleaned)

    code_match = re.search(r"([0-9][0-9.,]*)\s*(USD|EUR|GBP|JPY)", cleaned)
    if code_match:
        number = code_match.group(1)
        currency = code_match.group(2)
        amount = parse_number(number)
        if amount is not None:
            return Price(amount=amount, currency=currency, raw=cleaned)

    generic_match = re.search(r"([0-9][0-9.,]*)", cleaned)
    if generic_match:
        number = generic_match.group(1)
        amount = parse_number(number)
        if amount is not None:
            return Price(amount=amount, currency="", raw=cleaned)

    return None


def parse_number(value: str) -> Optional[float]:
    if not value:
        return None
    candidate = value.strip()
    if "," in candidate and "." in candidate:
        if candidate.rfind(".") > candidate.rfind(","):
            candidate = candidate.replace(",", "")
        else:
            candidate = candidate.replace(".", "").replace(",", ".")
    elif "," in candidate and "." not in candidate:
        if re.match(r"^\d+,\d{2}$", candidate):
            candidate = candidate.replace(",", ".")
        else:
            candidate = candidate.replace(",", "")
    try:
        return float(candidate)
    except ValueError:
        return None


def select_text(card: BeautifulSoup, selectors: Iterable[str]) -> Optional[str]:
    for selector in selectors:
        element = card.select_one(selector)
        if element:
            text = element.get_text(" ", strip=True)
            if text:
                return text
    return None


def select_attr(
    card: BeautifulSoup, selectors: Iterable[str], attr: str
) -> Optional[str]:
    for selector in selectors:
        element = card.select_one(selector)
        if element and element.get(attr):
            return element.get(attr)
    return None


def parse_discount_percent(text: str | None) -> Optional[int]:
    if not text:
        return None
    match = re.search(r"(\d{1,3})\s*%\s*off", text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    return None


def build_item_from_card(
    card: BeautifulSoup, domain: str, source: str, affiliate_tag: str
) -> Optional[Item]:
    title = select_text(
        card,
        [
            "h2 a span",
            "h2 span",
            "span.a-size-medium",
            "span.a-text-normal",
            "a.a-link-normal span",
        ],
    )
    if not title:
        return None

    url = select_attr(card, ["h2 a", "a.a-link-normal"], "href")
    if not url:
        return None

    product_url = normalize_product_url(url, domain)
    asin = card.get("data-asin") or extract_asin(product_url)

    image_url = select_attr(card, ["img"], "src") or select_attr(
        card, ["img"], "data-src"
    )

    current_price = extract_price_from_card(card)
    if not current_price:
        return None

    old_price = extract_old_price_from_card(card)
    discount_percent = parse_discount_percent(card.get_text(" ", strip=True))

    if not discount_percent and old_price:
        discount_percent = compute_discount_percent(old_price, current_price)

    item = Item(
        title=title,
        current_price=current_price.display(),
        old_price=old_price.display() if old_price else None,
        discount_percent=discount_percent,
        product_url=product_url,
        affiliate_url=add_affiliate_tag(product_url, affiliate_tag),
        image_url=image_url,
        asin=asin,
        source=source,
    )
    return item


def extract_price_from_card(card: BeautifulSoup) -> Optional[Price]:
    selectors = [
        "span.a-price > span.a-offscreen",
        "span.a-price[data-a-color='price'] span.a-offscreen",
        "span.a-color-price",
    ]
    text = select_text(card, selectors)
    if text:
        return parse_price(text)

    whole = select_text(card, ["span.a-price-whole"])
    fraction = select_text(card, ["span.a-price-fraction"])
    if whole:
        combined = whole
        if fraction:
            combined = f"{whole}.{fraction}"
        return parse_price(combined)

    return None


def extract_old_price_from_card(card: BeautifulSoup) -> Optional[Price]:
    selectors = [
        "span.a-text-price > span.a-offscreen",
        "span[data-a-strike='true'] span.a-offscreen",
    ]
    text = select_text(card, selectors)
    if text:
        return parse_price(text)
    return None


def compute_discount_percent(old_price: Price, current_price: Price) -> Optional[int]:
    if old_price.amount <= 0 or current_price.amount <= 0:
        return None
    if old_price.amount <= current_price.amount:
        return None
    discount = (1 - current_price.amount / old_price.amount) * 100
    return int(round(discount))


def dedupe_items(items: list[Item]) -> list[Item]:
    seen: set[str] = set()
    unique: list[Item] = []
    for item in items:
        key = item.asin or item.product_url
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def parse_deals_page(html: str, domain: str, affiliate_tag: str) -> list[Item]:
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select(
        "div[data-testid*='deal-card'], div[data-asin], div[data-deal-id]"
    )
    if not cards:
        cards = soup.select("div.DealGridItem, div.dealContainer")

    items: list[Item] = []
    for card in cards:
        item = build_item_from_card(card, domain, "todays_deals", affiliate_tag)
        if item:
            items.append(item)
    return items


def parse_search_page(html: str, domain: str, affiliate_tag: str) -> list[Item]:
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select("div.s-result-item[data-asin]")
    items: list[Item] = []
    for card in cards:
        item = build_item_from_card(card, domain, "search", affiliate_tag)
        if item:
            items.append(item)
    return items


def pick_discount_filter_id(pct_off_min: int) -> Optional[str]:
    thresholds = [70, 50, 25, 10]
    for threshold in thresholds:
        if pct_off_min >= threshold:
            return DISCOUNT_FILTERS[threshold]
    return None


def fetch_todays_deals(client: HttpClient, config: Config) -> list[Item]:
    url = f"https://{config.amazon_domain}/gp/goldbox?ref_=nav_cs_gb"
    logging.info("Fetching Today's Deals: %s", url)
    html = client.get(url)
    return parse_deals_page(html, config.amazon_domain, config.affiliate_tag)


def fetch_search_results(client: HttpClient, config: Config) -> list[Item]:
    items: list[Item] = []
    discount_filter_id = pick_discount_filter_id(config.pct_off_min)

    for term in config.search_terms:
        params = {"k": term}
        if discount_filter_id:
            params["p_n_pct-off-with-tax"] = discount_filter_id
        query = urlencode(params)
        url = f"https://{config.amazon_domain}/s?{query}"
        logging.info("Searching deals for term '%s': %s", term, url)
        html = client.get(url)
        term_items = parse_search_page(html, config.amazon_domain, config.affiliate_tag)
        items.extend(term_items)

    return items


def filter_and_sort_items(items: list[Item], config: Config) -> list[Item]:
    if config.pct_off_min <= 0:
        return items
    filtered: list[Item] = []
    for item in items:
        if item.discount_percent is None:
            continue
        if item.discount_percent < config.pct_off_min:
            continue
        filtered.append(item)
    filtered.sort(key=lambda item: item.discount_percent or 0, reverse=True)
    return filtered


def render_html(items: list[Item], update_date: str, source: str) -> None:
    env = Environment(
        loader=FileSystemLoader(ROOT_DIR),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template(TEMPLATE_PATH.name)
    html = template.render(update_date=update_date, items=items, source=source)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    INDEX_HTML_PATH.write_text(html, encoding="utf-8")
    if not NOJEKYLL_PATH.exists():
        NOJEKYLL_PATH.write_text("", encoding="utf-8")


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def load_last_success() -> Optional[dict]:
    if not LAST_SUCCESS_PATH.exists():
        return None
    try:
        return json.loads(LAST_SUCCESS_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def build_payload(items: list[Item], update_date: str, source: str) -> dict:
    return {
        "update_date": update_date,
        "source": source,
        "item_count": len(items),
        "items": [item.to_dict() for item in items],
    }


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main() -> int:
    configure_logging()
    try:
        config = load_config()
    except ValueError as exc:
        logging.error("Configuration error: %s", exc)
        return 2

    client = HttpClient(config)
    items: list[Item] = []
    source = ""

    try:
        items = fetch_todays_deals(client, config)
        source = "todays_deals"
        logging.info("Today's Deals parsed: %s items", len(items))
    except FetchError as exc:
        logging.warning("Today's Deals failed: %s", exc)

    if not items:
        try:
            items = fetch_search_results(client, config)
            source = "search"
            logging.info("Search results parsed: %s items", len(items))
        except FetchError as exc:
            logging.warning("Search fallback failed: %s", exc)

    items = dedupe_items(items)
    items = filter_and_sort_items(items, config)
    if config.max_items > 0:
        items = items[: config.max_items]

    if not items:
        logging.error("No items collected. Falling back to last_success.json.")
        cached = load_last_success()
        if cached:
            render_html(cached.get("items", []), cached.get("update_date", ""), "cache")
            write_json(DATA_JSON_PATH, cached)
            logging.info("Rendered cached data from last_success.json")
        else:
            logging.error("No last_success.json available. Nothing to render.")
        return 1

    update_date = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    payload = build_payload(items, update_date, source)

    render_html(items, update_date, source)
    write_json(DATA_JSON_PATH, payload)
    write_json(LAST_SUCCESS_PATH, payload)

    logging.info(
        "Done. Items=%s, Source=%s, Updated=%s",
        len(items),
        source,
        update_date,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
