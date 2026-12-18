#!/usr/bin/env python3
"""Capture aviation software tenders, RFPs, RFIs and awards from public procurement sources."""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
if str(Path(__file__).parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).parent))

from capture_searxng import PublicRedirectHandler, is_public_http_url

CONFIG_PATH = Path(__file__).with_name("rfp_sources.json")
DEFAULT_OUTPUT = ROOT / "data" / "rfps.json"
USER_AGENT = "CathayTech-CompetitorTrackingEngine/0.1 (+procurement-research)"

TED_URL = "https://api.ted.europa.eu/v3/notices/search"
CONTRACTS_FINDER_URL = "https://www.contractsfinder.service.gov.uk/api/rest/2/search_notices/json"
CANADABUYS_URL = "https://canadabuys.canada.ca/opendata/pub/openTenderNotice-ouvertAvisAppelOffres.csv"
WORLD_BANK_URL = "https://search.worldbank.org/api/v2/procnotices"
SAM_URL = "https://api.sam.gov/opportunities/v2/search"
SECOP_URL = "https://www.datos.gov.co/resource/p6dx-8zbt.json"
PNCP_URL = "https://pncp.gov.br/api/search/"
TED_FIELDS = [
    "publication-number",
    "notice-title",
    "buyer-name",
    "buyer-country",
    "publication-date",
    "deadline-receipt-tender-date-lot",
    "notice-type",
    "links",
    "description-lot",
    "estimated-value-lot",
    "estimated-value-cur-lot",
]
STATUSES = {"open", "planned", "awarded", "closed", "cancelled", "unknown"}
# TED titles read "Country – CPV category – buyer title"; aerial survey and services lots use the same flight words.
TED_RELEVANT_CATEGORY = re.compile(r"software|information system|IT services|data|computer|tablet|navigation|air traffic|aviation ground support|systems support", re.I)


class Relevance:
    def __init__(self, config: dict):
        self.terms = [(item["label"], re.compile(item["pattern"], re.I)) for item in config.get("terms", [])]
        self.term_focus = {item["label"]: item.get("focus", "adjacent") for item in config.get("terms", [])}
        self.focus_order = config.get("focus_order") or ["eff", "planning", "efb", "adjacent"]
        self.competitors = [(item["name"], re.compile(item["pattern"], re.I)) for item in config.get("competitors", [])]
        self.exclusions = [re.compile(pattern, re.I) for pattern in config.get("exclusions", [])]
        self.aviation = re.compile(config.get("aviation_context") or "flight", re.I)

    def assess(self, title: str, summary: str, trusted_match: str | None = None) -> tuple[list[str], list[str]] | None:
        content = f"{title}\n{summary}"
        if not self.aviation.search(content):
            return None
        terms = [label for label, pattern in self.terms if pattern.search(content)]
        competitors = [name for name, pattern in self.competitors if pattern.search(content)]
        if not competitors and any(pattern.search(content) for pattern in self.exclusions):
            return None
        if not terms and not competitors:
            if not trusted_match:
                return None
            terms = [label for label, pattern in self.terms if pattern.search(trusted_match)] or [trusted_match]
        return terms, competitors

    def focus(self, terms: list[str]) -> str:
        levels = {self.term_focus.get(term, "adjacent") for term in terms}
        return next((level for level in self.focus_order if level in levels), "adjacent")


def clean_text(value: object, limit: int = 1200) -> str:
    if value is None:
        return ""
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(value)))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def localized(value: object) -> str:
    if isinstance(value, dict):
        for language in ("eng", "en"):
            if value.get(language):
                return localized(value[language])
        return localized(next(iter(value.values()), ""))
    if isinstance(value, list):
        return " ".join(localized(item) for item in value if item)
    return clean_text(value)


def first(value: object) -> object:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def parse_date(value: object) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    match = re.match(r"(\d{4}-\d{2}-\d{2})", raw)
    if match:
        try:
            return date.fromisoformat(match.group(1))
        except ValueError:
            return None
    for pattern in ("%d-%b-%Y", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw[:11], pattern).date()
        except ValueError:
            continue
    return None


def iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


UNDATED_OPEN_DAYS = 60


def status_from_deadline(deadline: date | None, today: date, default: str = "open", published: date | None = None) -> str:
    if deadline and deadline < today:
        return "closed"
    # Notices without a deadline cannot stay open indefinitely.
    if not deadline and default == "open" and published and published < today - timedelta(days=UNDATED_OPEN_DAYS):
        return "closed"
    return default


def notice_id(source: str, native: str) -> str:
    digest = hashlib.sha1(f"{source}|{native}".encode("utf-8")).hexdigest()[:12]
    return f"rfp-{source}-{digest}"


def money(amount: object, currency: object) -> dict | None:
    try:
        number = float(first(amount))
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    code = first(currency)
    return {"amount": round(number, 2), "currency": str(code or "").upper() or None}


RETRY_STATUSES = {429, 502, 503, 504}
MAX_RETRY_WAIT_SECONDS = 180


def retry_wait(error: urllib.error.HTTPError, attempt: int) -> float:
    try:
        requested = float(error.headers.get("Retry-After") or 0)
    except (TypeError, ValueError):
        requested = 0
    return min(MAX_RETRY_WAIT_SECONDS, max(requested, 5 * 2 ** attempt))


def http_json(url: str, payload: dict | None = None, timeout: int = 40, retries: int = 2, sleep=time.sleep) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code not in RETRY_STATUSES or attempt == retries:
                raise RuntimeError(f"HTTP {error.code} from {urllib.parse.urlsplit(url).netloc}") from None
            sleep(retry_wait(error, attempt))
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as error:
            if attempt == retries:
                raise RuntimeError(f"{type(error).__name__} from {urllib.parse.urlsplit(url).netloc}") from None
            sleep(5 * 2 ** attempt)
    raise RuntimeError("unreachable")


def http_text(url: str, timeout: int = 90) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/csv,*/*"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8-sig", errors="replace")


def build_item(
    *,
    source: str,
    source_label: str,
    native_id: str,
    title: str,
    summary: str,
    url: str,
    buyer: str,
    country: str,
    region: str,
    published: date | None,
    deadline: date | None,
    status: str,
    notice_type: str,
    value: dict | None,
    terms: list[str],
    competitors: list[str],
    supplier: str = "",
) -> dict:
    return {
        "id": notice_id(source, native_id),
        "source": source,
        "source_label": source_label,
        "native_id": native_id,
        "title": title[:400],
        "summary": summary[:1200],
        "url": url,
        "buyer": buyer[:200],
        "country": country,
        "region": region,
        "published": iso(published),
        "deadline": iso(deadline),
        "status": status if status in STATUSES else "unknown",
        "notice_type": notice_type,
        "value": value,
        "matched_terms": terms,
        "competitors": competitors,
        "supplier": supplier[:200],
    }


def ted_status(notice_type: str, deadline: date | None, today: date, published: date | None = None) -> str:
    kind = (notice_type or "").lower()
    if kind.startswith("pin"):
        return "planned"
    if kind.startswith(("can", "veat")):
        return "awarded"
    if kind.startswith("cn"):
        return status_from_deadline(deadline, today, published=published)
    return "unknown"


def normalize_ted(notice: dict, phrase: str, relevance: Relevance, today: date) -> dict | None:
    title = localized(notice.get("notice-title"))
    summary = localized(notice.get("description-lot"))
    parts = [part.strip() for part in re.split(r"\s+[–-]\s+", title, maxsplit=2)]
    if len(parts) == 3 and not TED_RELEVANT_CATEGORY.search(parts[1]):
        return None
    assessed = relevance.assess(title, summary, trusted_match=phrase)
    if not assessed or not title:
        return None
    number = str(notice.get("publication-number") or "")
    if not number:
        return None
    deadline = parse_date(first(notice.get("deadline-receipt-tender-date-lot")))
    published = parse_date(notice.get("publication-date"))
    notice_type = str(notice.get("notice-type") or "")
    links = (notice.get("links") or {}).get("html") or {}
    url = links.get("ENG") or next(iter(links.values()), f"https://ted.europa.eu/en/notice/-/detail/{number}")
    return build_item(
        source="ted",
        source_label="TED · EU",
        native_id=str(first(notice.get("procedure-identifier")) or number),
        title=title,
        summary=summary,
        url=url,
        buyer=localized(notice.get("buyer-name")),
        country=str(first(notice.get("buyer-country")) or ""),
        region="Europe",
        published=published,
        deadline=deadline,
        status=ted_status(notice_type, deadline, today, published),
        notice_type=notice_type,
        value=money(notice.get("estimated-value-lot"), notice.get("estimated-value-cur-lot")),
        terms=assessed[0],
        competitors=assessed[1],
    )


def latest_per_procedure(items: list[dict]) -> list[dict]:
    procedures: dict[str, dict] = {}
    for item in items:
        current = procedures.get(item["id"])
        if current:
            terms = list(dict.fromkeys([*current["matched_terms"], *item["matched_terms"]]))
            competitors = list(dict.fromkeys([*current["competitors"], *item["competitors"]]))
            if (item["published"] or "") < (current["published"] or ""):
                item = current
            item = {**item, "matched_terms": terms, "competitors": competitors}
        procedures[item["id"]] = item
    return list(procedures.values())


def capture_ted(config: dict, relevance: Relevance, since: date, today: date, fetch=http_json) -> list[dict]:
    items = []
    for phrase in config.get("search_phrases", []):
        query = f'FT~"{phrase}" AND PD>={since:%Y%m%d}'
        payload = fetch(TED_URL, {"query": query, "fields": [*TED_FIELDS, "procedure-identifier"], "limit": 100, "page": 1})
        for notice in payload.get("notices") or []:
            item = normalize_ted(notice, phrase, relevance, today)
            if item:
                items.append(item)
        time.sleep(0.3)
    return latest_per_procedure(items)


FIND_TENDER_URL = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages"
FIND_TENDER_MAX_PAGES = 15


def find_tender_status(release: dict, deadline: date | None, today: date, published: date | None) -> str:
    tags = {str(tag).lower() for tag in release.get("tag") or []}
    tender_status = str((release.get("tender") or {}).get("status") or "").lower()
    if tender_status in {"cancelled", "unsuccessful", "withdrawn"}:
        return "cancelled"
    if tags & {"award", "awardupdate", "contract", "contractupdate"} or tender_status == "complete":
        return "awarded"
    if "planning" in tags or tender_status == "planning":
        return "planned"
    return status_from_deadline(deadline, today, published=published)


def normalize_find_tender(release: dict, relevance: Relevance, today: date) -> dict | None:
    tender = release.get("tender") or {}
    title = clean_text(tender.get("title"), 400)
    summary = clean_text(tender.get("description"))
    assessed = relevance.assess(title, summary)
    native = clean_text(release.get("ocid") or release.get("id"), 80)
    if not assessed or not title or not native:
        return None
    deadline = parse_date((tender.get("tenderPeriod") or {}).get("endDate"))
    published = parse_date(release.get("date"))
    value = tender.get("value") or {}
    return build_item(
        source="find_tender",
        source_label="Find a Tender · UK",
        native_id=native,
        title=title,
        summary=summary,
        url=f"https://www.find-tender.service.gov.uk/Notice/{urllib.parse.quote(str(release.get('id') or ''))}",
        buyer=clean_text((release.get("buyer") or {}).get("name"), 200),
        country="GBR",
        region="Europe",
        published=published,
        deadline=deadline,
        status=find_tender_status(release, deadline, today, published),
        notice_type=", ".join(str(tag) for tag in release.get("tag") or [])[:80],
        value=money(value.get("amount"), value.get("currency")),
        terms=assessed[0],
        competitors=assessed[1],
    )


def capture_find_tender(
    config: dict,
    relevance: Relevance,
    since: date,
    today: date,
    fetch=http_json,
    start: datetime | None = None,
    end: datetime | None = None,
    cursor: dict | None = None,
    max_pages: int = FIND_TENDER_MAX_PAGES,
) -> list[dict]:
    end = end or datetime.now(timezone.utc)
    start = start or end - timedelta(days=30)
    items: list[dict] = []
    pages = 0
    scanned_to = start
    failure = None
    window_start = start
    while window_start < end and pages < max_pages:
        window_end = min(window_start + timedelta(days=1), end)
        query = urllib.parse.urlencode({
            "updatedFrom": window_start.strftime("%Y-%m-%dT%H:%M:%S"),
            "updatedTo": window_end.strftime("%Y-%m-%dT%H:%M:%S"),
            "limit": 100,
        })
        url: str | None = f"{FIND_TENDER_URL}?{query}"
        window_items = []
        try:
            while url and pages < max_pages:
                payload = fetch(url)
                pages += 1
                for release in payload.get("releases") or []:
                    item = normalize_find_tender(release, relevance, today)
                    if item:
                        window_items.append(item)
                next_url = (payload.get("links") or {}).get("next")
                url = next_url if isinstance(next_url, str) and next_url.startswith(FIND_TENDER_URL) else None
                if url:
                    time.sleep(3.0)
        except RuntimeError as error:
            failure = str(error)
            break
        if url:
            break
        items.extend(window_items)
        scanned_to = window_end
        window_start = window_end
    if failure and scanned_to == start:
        raise RuntimeError(failure)
    if cursor is not None:
        cursor["scanned_to"] = scanned_to.isoformat(timespec="seconds")
        cursor["complete"] = scanned_to >= end
        cursor["pages"] = pages
        if failure:
            cursor["error"] = failure
    return latest_per_procedure(items)


def contracts_finder_status(item: dict, deadline: date | None, today: date) -> str:
    status = str(item.get("noticeStatus") or "").lower()
    kind = str(item.get("noticeType") or "").lower()
    if kind in {"pipeline", "earlyengagement", "early engagement", "futureopportunity"}:
        return "planned"
    if status == "awarded":
        return "awarded"
    if status == "withdrawn":
        return "cancelled"
    if status == "closed":
        return "closed"
    if status == "open":
        return status_from_deadline(deadline, today)
    return "unknown"


def normalize_contracts_finder(notice: dict, relevance: Relevance, today: date) -> dict | None:
    item = notice.get("item") or notice
    title = clean_text(item.get("title"), 400)
    summary = clean_text(item.get("description"))
    assessed = relevance.assess(title, summary)
    native = str(item.get("id") or "")
    if not assessed or not title or not native:
        return None
    deadline = parse_date(item.get("deadlineDate"))
    return build_item(
        source="contracts_finder",
        source_label="Contracts Finder · UK",
        native_id=native,
        title=title,
        summary=summary,
        url=f"https://www.contractsfinder.service.gov.uk/Notice/{urllib.parse.quote(native)}",
        buyer=clean_text(item.get("organisationName"), 200),
        country="GBR",
        region="Europe",
        published=parse_date(item.get("publishedDate")),
        deadline=deadline,
        status=contracts_finder_status(item, deadline, today),
        notice_type=clean_text(item.get("noticeType"), 80),
        value=money(item.get("valueHigh") or item.get("valueLow"), "GBP"),
        terms=assessed[0],
        competitors=assessed[1],
    )


def capture_contracts_finder(config: dict, relevance: Relevance, since: date, today: date, fetch=http_json) -> list[dict]:
    items = []
    for phrase in config.get("search_phrases", []):
        payload = fetch(CONTRACTS_FINDER_URL, {
            "searchCriteria": {"keyword": f'"{phrase}"', "publishedFrom": f"{since.isoformat()}T00:00:00"},
            "size": 100,
        })
        for notice in payload.get("noticeList") or []:
            item = normalize_contracts_finder(notice, relevance, today)
            if item:
                items.append(item)
        time.sleep(0.3)
    return items


def normalize_canadabuys(row: dict, relevance: Relevance, today: date) -> dict | None:
    title = clean_text(row.get("title-titre-eng"), 400)
    summary = clean_text(row.get("tenderDescription-descriptionAppelOffres-eng"))
    assessed = relevance.assess(title, summary)
    native = clean_text(row.get("referenceNumber-numeroReference"), 80)
    if not assessed or not title or not native:
        return None
    deadline = parse_date(row.get("tenderClosingDate-appelOffresDateCloture"))
    published = parse_date(row.get("publicationDate-datePublication"))
    status = str(row.get("tenderStatus-appelOffresStatut-eng") or "").lower()
    return build_item(
        source="canadabuys",
        source_label="CanadaBuys · Canada",
        native_id=native,
        title=title,
        summary=summary,
        url=clean_text(row.get("noticeURL-URLavis-eng"), 500) or "https://canadabuys.canada.ca/en/tender-opportunities",
        buyer=clean_text(row.get("contractingEntityName-nomEntitContractante-eng"), 200),
        country="CAN",
        region="North America",
        published=published,
        deadline=deadline,
        status=status_from_deadline(deadline, today, "open" if status in {"open", ""} else "closed", published),
        notice_type=clean_text(row.get("noticeType-avisType-eng"), 80),
        value=None,
        terms=assessed[0],
        competitors=assessed[1],
    )


def capture_canadabuys(config: dict, relevance: Relevance, since: date, today: date, fetch_text=http_text) -> list[dict]:
    rows = csv.DictReader(io.StringIO(fetch_text(CANADABUYS_URL)))
    return [item for row in rows if (item := normalize_canadabuys(row, relevance, today))]


WORLD_BANK_REGIONS = {
    "AFRICA": "Africa",
    "EAST ASIA AND PACIFIC": "Asia-Pacific",
    "SOUTH ASIA": "Asia-Pacific",
    "EUROPE AND CENTRAL ASIA": "Europe",
    "LATIN AMERICA AND CARIBBEAN": "Latin America",
    "MIDDLE EAST AND NORTH AFRICA": "Middle East",
}


def world_bank_status(notice_type: str, deadline: date | None, today: date, published: date | None = None) -> str:
    kind = notice_type.lower()
    if "award" in kind:
        return "awarded"
    if "general procurement" in kind:
        return "planned"
    return status_from_deadline(deadline, today, published=published)


def normalize_world_bank(notice: dict, relevance: Relevance, today: date) -> dict | None:
    title = clean_text(notice.get("bid_description") or notice.get("project_name"), 400)
    summary = clean_text(notice.get("notice_text"))
    assessed = relevance.assess(title, summary)
    native = clean_text(notice.get("id"), 40)
    if not assessed or not title or not native:
        return None
    notice_type = clean_text(notice.get("notice_type"), 80)
    deadline = parse_date(notice.get("submission_deadline_date"))
    published = parse_date(notice.get("noticedate"))
    region_name = clean_text(notice.get("regionname"), 80).upper()
    return build_item(
        source="world_bank",
        source_label="World Bank",
        native_id=native,
        title=title,
        summary=summary,
        url=f"https://projects.worldbank.org/en/projects-operations/procurement-detail/{urllib.parse.quote(native)}",
        buyer=clean_text(notice.get("contact_organization") or notice.get("project_name"), 200),
        country=clean_text(notice.get("project_ctry_name"), 80),
        region=WORLD_BANK_REGIONS.get(region_name, "Global"),
        published=published,
        deadline=deadline,
        status=world_bank_status(notice_type, deadline, today, published),
        notice_type=notice_type,
        value=None,
        terms=assessed[0],
        competitors=assessed[1],
    )


def capture_world_bank(config: dict, relevance: Relevance, since: date, today: date, fetch=http_json) -> list[dict]:
    items = []
    for phrase in config.get("search_phrases", []):
        query = urllib.parse.urlencode({"format": "json", "qterm": f'"{phrase}"', "rows": 50})
        payload = fetch(f"{WORLD_BANK_URL}?{query}")
        for notice in payload.get("procnotices") or []:
            item = normalize_world_bank(notice, relevance, today)
            if item and (not item["published"] or item["published"] >= since.isoformat()):
                items.append(item)
        time.sleep(0.3)
    return items


def sam_status(notice: dict, deadline: date | None, today: date) -> str:
    kind = str(notice.get("type") or "").lower()
    if "award" in kind:
        return "awarded"
    if any(word in kind for word in ("presolicitation", "sources sought", "special notice")):
        return "planned"
    if str(notice.get("active") or "").lower() == "no":
        return "closed"
    return status_from_deadline(deadline, today, published=parse_date(notice.get("postedDate")))


def normalize_sam(notice: dict, relevance: Relevance, today: date) -> dict | None:
    title = clean_text(notice.get("title"), 400)
    summary = clean_text(notice.get("fullParentPathName"))
    assessed = relevance.assess(title, summary)
    native = clean_text(notice.get("noticeId"), 80)
    if not assessed or not title or not native:
        return None
    deadline = parse_date(notice.get("responseDeadLine"))
    award = notice.get("award") or {}
    return build_item(
        source="sam_gov",
        source_label="SAM.gov · US",
        native_id=native,
        title=title,
        summary=summary,
        url=clean_text(notice.get("uiLink"), 500) or f"https://sam.gov/opp/{native}/view",
        buyer=clean_text(notice.get("fullParentPathName"), 200).split(".")[0],
        country="USA",
        region="North America",
        published=parse_date(notice.get("postedDate")),
        deadline=deadline,
        status=sam_status(notice, deadline, today),
        notice_type=clean_text(notice.get("type"), 80),
        value=money(award.get("amount"), "USD"),
        terms=assessed[0],
        competitors=assessed[1],
    )


def capture_sam(config: dict, relevance: Relevance, since: date, today: date, fetch=http_json, api_key: str = "") -> list[dict]:
    items = []
    start = max(since, today - timedelta(days=364))
    for phrase in config.get("search_phrases", []):
        query = urllib.parse.urlencode({
            "api_key": api_key,
            "postedFrom": start.strftime("%m/%d/%Y"),
            "postedTo": today.strftime("%m/%d/%Y"),
            "title": phrase,
            "limit": 100,
        })
        try:
            payload = fetch(f"{SAM_URL}?{query}")
        except RuntimeError as error:
            raise RuntimeError(str(error).replace(api_key, "***") if api_key else str(error)) from None
        for notice in payload.get("opportunitiesData") or []:
            item = normalize_sam(notice, relevance, today)
            if item:
                items.append(item)
        time.sleep(0.5)
    return items


def capture_searxng(config: dict, relevance: Relevance, since: date, today: date, fetch=http_json, base_url: str = "") -> list[dict]:
    items = []
    time_range = "month" if (today - since).days <= 31 else "year"
    for phrase in config.get("searxng_queries", []):
        query = urllib.parse.urlencode({"q": phrase, "format": "json", "categories": "general", "language": "all", "time_range": time_range})
        payload = fetch(f"{base_url.rstrip('/')}/search?{query}")
        for result in payload.get("results") or []:
            url = result.get("url")
            title = clean_text(result.get("title"), 400)
            summary = clean_text(result.get("content"))
            if not isinstance(url, str) or not url.startswith(("http://", "https://")) or not title:
                continue
            assessed = relevance.assess(title, summary)
            if not assessed:
                continue
            host = urllib.parse.urlsplit(url).netloc.removeprefix("www.")
            items.append(build_item(
                source="searxng",
                source_label=f"Web search · {host}",
                native_id=url.split("#")[0].rstrip("/"),
                title=title,
                summary=summary,
                url=url,
                buyer="",
                country="",
                region="Global",
                published=parse_date(result.get("publishedDate")),
                deadline=None,
                status="unknown",
                notice_type="Web result",
                value=None,
                terms=assessed[0],
                competitors=assessed[1],
            ))
        time.sleep(0.5)
    return items


NOT_DEFINED = {"", "no definido", "no adjudicado", "none", "null"}


def defined(value: object, limit: int = 200) -> str:
    text = clean_text(value, limit)
    return "" if text.casefold() in NOT_DEFINED else text


def secop_status(row: dict, deadline: date | None, today: date, published: date | None) -> str:
    state = str(row.get("estado_del_procedimiento") or "").casefold()
    if str(row.get("adjudicado") or "").casefold() == "si" or state in {"seleccionado", "adjudicado", "celebrado"}:
        return "awarded"
    if any(word in state for word in ("cancelado", "desierto", "suspendido")):
        return "cancelled"
    if str(row.get("estado_de_apertura_del_proceso") or "").casefold() == "cerrado":
        return "closed"
    return status_from_deadline(deadline, today, published=published)


def normalize_secop(row: dict, relevance: Relevance, today: date) -> dict | None:
    title = clean_text(row.get("nombre_del_procedimiento"), 400)
    summary = clean_text(row.get("descripci_n_del_procedimiento"))
    assessed = relevance.assess(title, summary)
    native = clean_text(row.get("id_del_proceso"), 80)
    if not assessed or not title or not native:
        return None
    deadline = parse_date(row.get("fecha_de_recepcion_de"))
    published = parse_date(row.get("fecha_de_publicacion_del"))
    link = row.get("urlproceso")
    url = clean_text(link.get("url") if isinstance(link, dict) else link, 500)
    if "Login" in url or not url.startswith("https://"):
        url = f"https://community.secop.gov.co/Public/Tendering/OpportunityDetail/Index?noticeUID={urllib.parse.quote(native)}"
    awarded = money(row.get("valor_total_adjudicacion"), "COP")
    return build_item(
        source="secop",
        source_label="SECOP II · Colombia",
        native_id=native,
        title=title,
        summary=summary,
        url=url,
        buyer=clean_text(row.get("entidad"), 200),
        country="COL",
        region="Latin America",
        published=published,
        deadline=deadline,
        status=secop_status(row, deadline, today, published),
        notice_type=clean_text(row.get("modalidad_de_contratacion"), 80),
        value=awarded or money(row.get("precio_base"), "COP"),
        terms=assessed[0],
        competitors=assessed[1],
        supplier=defined(row.get("nombre_del_proveedor")),
    )


def capture_secop(config: dict, relevance: Relevance, since: date, today: date, fetch=http_json) -> list[dict]:
    items = []
    for phrase in (config.get("national_queries") or {}).get("secop", []):
        query = urllib.parse.urlencode({
            "$q": phrase,
            "$where": f"fecha_de_publicacion_del >= '{since.isoformat()}T00:00:00'",
            "$order": "fecha_de_publicacion_del DESC",
            "$limit": 100,
        })
        payload = fetch(f"{SECOP_URL}?{query}")
        for row in payload if isinstance(payload, list) else []:
            item = normalize_secop(row, relevance, today)
            if item:
                items.append(item)
        time.sleep(0.5)
    return items


def pncp_status(row: dict, deadline: date | None, today: date, published: date | None) -> str:
    situation = str(row.get("situacao_nome") or "").casefold()
    if row.get("cancelado") or any(word in situation for word in ("revogad", "anulad", "suspens", "deserta", "fracassad")):
        return "cancelled"
    if row.get("tem_resultado") or "homologad" in situation:
        return "awarded"
    return status_from_deadline(deadline, today, published=published)


def normalize_pncp(row: dict, relevance: Relevance, today: date) -> dict | None:
    summary = clean_text(row.get("description"))
    title = clean_text(row.get("description"), 240) or clean_text(row.get("title"), 240)
    assessed = relevance.assess(title, f"{summary} {clean_text(row.get('informacao_complementar'))}")
    native = clean_text(row.get("numero_controle_pncp") or row.get("id"), 80)
    if not assessed or not title or not native:
        return None
    deadline = parse_date(row.get("data_fim_recebimento_propostas"))
    published = parse_date(row.get("data_publicacao_pncp"))
    path = clean_text(row.get("item_url"), 200)
    return build_item(
        source="pncp",
        source_label="PNCP · Brazil",
        native_id=native,
        title=title,
        summary=summary,
        url=f"https://pncp.gov.br/app/editais{path.removeprefix('/compras')}" if path.startswith("/compras/") else "https://pncp.gov.br/app/editais",
        buyer=clean_text(row.get("orgao_nome"), 200),
        country="BRA",
        region="Latin America",
        published=published,
        deadline=deadline,
        status=pncp_status(row, deadline, today, published),
        notice_type=clean_text(row.get("modalidade_licitacao_nome"), 80),
        value=money(row.get("valor_total_homologado") or row.get("valor_global") or row.get("valor_total_estimado"), "BRL"),
        terms=assessed[0],
        competitors=assessed[1],
        supplier=defined(row.get("fornecedor_nome")),
    )


def pncp_fetch(url: str) -> dict:
    return http_json(url, retries=1)


def capture_pncp(config: dict, relevance: Relevance, since: date, today: date, fetch=pncp_fetch, pause: float = 4.0) -> list[dict]:
    items = []
    attempts = failures = 0
    last_error = ""
    for phrase in (config.get("national_queries") or {}).get("pncp", []):
        for document_type in ("edital", "contrato"):
            query = urllib.parse.urlencode({"q": phrase, "tipos_documento": document_type, "ordenacao": "-data", "pagina": 1, "tam_pagina": 50})
            attempts += 1
            try:
                payload = fetch(f"{PNCP_URL}?{query}")
            except RuntimeError as error:
                failures += 1
                last_error = str(error)
                continue
            finally:
                time.sleep(pause)
            for row in payload.get("items") or []:
                item = normalize_pncp(row, relevance, today)
                if item and (not item["published"] or item["published"] >= since.isoformat()):
                    items.append(item)
    if attempts and failures == attempts:
        raise RuntimeError(last_error or "all PNCP searches failed")
    if failures:
        print(f"::warning::PNCP · Brazil: {failures} of {attempts} searches dropped by the server; they retry next run.", file=sys.stderr)
    return items


PORTAL_MAX_BYTES = 1_500_000
PORTAL_BLOCK_MARKERS = re.compile(r"just a moment|cf-browser-verification|captcha|access denied|request forbidden|sign in to continue|<input[^>]+type=[\"']password", re.I)
PORTAL_LINK = re.compile(r"<a\b[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)


def portal_entries(page: str, base_url: str) -> list[tuple[str, str]]:
    entries = []
    for href, label in PORTAL_LINK.findall(page):
        text = clean_text(label, 300)
        if len(text) >= 12:
            entries.append((text, urllib.parse.urljoin(base_url, html.unescape(href))))
    if not entries:
        for block in re.findall(r"<(?:tr|li|h[2-4]|p)\b[^>]*>(.*?)</(?:tr|li|h[2-4]|p)>", page, re.I | re.S):
            text = clean_text(block, 300)
            if len(text) >= 12:
                entries.append((text, base_url))
    return entries


def fetch_public_page(url: str, timeout: int = 20) -> tuple[str, str]:
    if not is_public_http_url(url):
        raise PermissionError("not a public http(s) address")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
    opener = urllib.request.build_opener(PublicRedirectHandler())
    with opener.open(request, timeout=timeout) as response:
        final_url = response.geturl()
        if not is_public_http_url(final_url):
            raise PermissionError("redirected to a non-public address")
        return response.read(PORTAL_MAX_BYTES).decode("utf-8", errors="replace"), final_url


def scan_portal(portal: dict, relevance: Relevance, today: date, fetch_page=fetch_public_page, is_public=is_public_http_url) -> tuple[str, list[dict]]:
    try:
        page, final_url = fetch_page(portal["url"])
    except PermissionError:
        return "invalid", []
    except urllib.error.HTTPError as error:
        return "blocked" if error.code in {401, 403, 429} else "unreachable", []
    except Exception:
        return "unreachable", []
    if PORTAL_BLOCK_MARKERS.search(page[:20000]):
        return "blocked", []
    items = []
    portal_host = urllib.parse.urlsplit(final_url).hostname or ""
    for text, link in portal_entries(page, final_url):
        assessed = relevance.assess(text, portal["airline"])
        if not assessed or not assessed[0] or not is_public(link):
            continue
        items.append(build_item(
            source="airline_portal",
            source_label=f"Airline portal · {portal['airline']}",
            native_id=f"{portal_host}|{link}|{text[:80]}",
            title=text,
            summary="",
            url=link,
            buyer=portal["airline"],
            country=portal.get("country", ""),
            region=portal.get("region") or "Global",
            published=None,
            deadline=None,
            status="unknown",
            notice_type="Airline procurement page",
            value=None,
            terms=assessed[0],
            competitors=assessed[1],
        ))
    return "ok", items


def capture_airline_portals(
    config: dict,
    relevance: Relevance,
    since: date,
    today: date,
    portals: list[dict] | None = None,
    scan=scan_portal,
    summary: dict | None = None,
) -> list[dict]:
    unique = list({portal["url"]: portal for portal in portals or []}.values())
    outcomes: dict[str, int] = {}
    items: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for outcome, found in pool.map(lambda portal: scan(portal, relevance, today), unique):
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            items.extend(found)
    if summary is not None:
        summary.update({"portals": len(unique), **outcomes})
    return items


def load_portals(path: Path | None) -> list[dict]:
    if not path or not path.exists():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    portals = []
    for row in rows if isinstance(rows, list) else []:
        airline = clean_text(row.get("airline"), 120) if isinstance(row, dict) else ""
        for url in re.findall(r"https?://[^\s,;<>\"']+", str(row.get("url") or "") if isinstance(row, dict) else ""):
            if airline:
                portals.append({"airline": airline, "url": url.rstrip(".)"), "country": clean_text(row.get("country"), 80), "region": clean_text(row.get("region"), 80)})
    return portals


def refresh_status(item: dict, today: date) -> dict:
    if item.get("status") != "open":
        return item
    status = status_from_deadline(parse_date(item.get("deadline")), today, published=parse_date(item.get("published")))
    return {**item, "status": status} if status != "open" else item


def merge_history(previous: list[dict], current: list[dict], since: date, today: date, now: str) -> list[dict]:
    known = {item["id"]: item for item in previous if isinstance(item, dict) and item.get("id")}
    merged: dict[str, dict] = {}
    for item in current:
        if item["id"] in merged:
            existing = merged[item["id"]]
            existing["matched_terms"] = list(dict.fromkeys([*existing["matched_terms"], *item["matched_terms"]]))
            continue
        prior = known.get(item["id"]) or {}
        first_seen = prior.get("first_seen") or now
        merged[item["id"]] = {**item, "published": item.get("published") or prior.get("published") or first_seen[:10], "first_seen": first_seen, "last_seen": now}
    for identifier, item in known.items():
        if identifier in merged:
            continue
        published = parse_date(item.get("published"))
        if item.get("status") == "open" or not published or published >= since:
            merged[identifier] = refresh_status(item, today)
    status_rank = {"open": 0, "planned": 1, "unknown": 2, "awarded": 3, "closed": 4, "cancelled": 5}
    ordered = sorted(merged.values(), key=lambda item: item.get("published") or "", reverse=True)
    return sorted(ordered, key=lambda item: (
        status_rank.get(item.get("status"), 9),
        (item.get("deadline") or "9999-12-31") if item.get("status") == "open" else "",
    ))


SourceRunner = Callable[[dict, Relevance, date, date], list[dict]]


def run_sources(sources: list[tuple[str, str, SourceRunner | None, str]], config: dict, relevance: Relevance, since: date, today: date) -> tuple[list[dict], list[dict]]:
    items: list[dict] = []
    health: list[dict] = []
    for key, label, runner, skip_reason in sources:
        if runner is None:
            health.append({"source": key, "label": label, "status": "skipped", "count": 0, "message": skip_reason})
            continue
        try:
            found = runner(config, relevance, since, today)
        except Exception as error:
            message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
            health.append({"source": key, "label": label, "status": "error", "count": 0, "message": message[:200]})
            print(f"::warning::{label} RFP capture failed: {message[:200]}", file=sys.stderr)
            continue
        unique = {item["id"]: item for item in found}
        items.extend(found)
        health.append({"source": key, "label": label, "status": "ok", "count": len(unique), "message": None})
        print(f"[rfp] {label}: {len(unique)} relevant notices")
    return items, health


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture aviation software procurement notices")
    parser.add_argument("--days", type=int, default=730)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--portals", type=Path, default=ROOT / "data" / "raw" / "capture_rfp-portals.json")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be at least 1")

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    relevance = Relevance(config)
    now = datetime.now(timezone.utc)
    today = now.date()
    since = today - timedelta(days=args.days)
    previous_payload: dict = {}
    if args.output.exists():
        try:
            previous_payload = json.loads(args.output.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous_payload = {}
    previous = previous_payload.get("items", []) if isinstance(previous_payload, dict) else []
    find_tender_cursor: dict = {}
    prior_scan = None
    try:
        prior_scan = datetime.fromisoformat(str(previous_payload["cursors"]["find_tender"]["scanned_to"]))
    except (KeyError, TypeError, ValueError):
        prior_scan = None
    find_tender_start = now - timedelta(days=30)
    if prior_scan and prior_scan.tzinfo and find_tender_start < prior_scan <= now:
        find_tender_start = prior_scan - timedelta(minutes=10)
    sam_key = os.environ.get("SAM_GOV_API_KEY", "").strip()
    searxng_url = os.environ.get("SEARXNG_BASE_URL", "").strip()
    portals = load_portals(args.portals)
    portal_summary: dict = {}
    sources = [
        ("ted", "TED · EU", capture_ted, ""),
        ("find_tender", "Find a Tender · UK", lambda *values: capture_find_tender(*values, start=find_tender_start, end=now, cursor=find_tender_cursor), ""),
        ("canadabuys", "CanadaBuys · Canada", capture_canadabuys, ""),
        ("secop", "SECOP II · Colombia", capture_secop, ""),
        ("pncp", "PNCP · Brazil", capture_pncp, ""),
        ("world_bank", "World Bank", capture_world_bank, ""),
        ("airline_portal", "Airline portals · Airtable", (lambda *values: capture_airline_portals(*values, portals=portals, summary=portal_summary)) if portals else None, "No Airtable RFP Website list (needs AIRTABLE_API_TOKEN)"),
        ("sam_gov", "SAM.gov · US", (lambda *values: capture_sam(*values, api_key=sam_key)) if sam_key else None, "SAM_GOV_API_KEY is not set"),
        ("searxng", "SearXNG web search", (lambda *values: capture_searxng(*values, base_url=searxng_url)) if searxng_url else None, "SEARXNG_BASE_URL is not set"),
    ]
    items, health = run_sources(sources, config, relevance, since, today)
    for entry in health:
        if entry["source"] == "airline_portal" and portal_summary:
            entry["portals"] = portal_summary
            entry["message"] = f"{portal_summary.get('ok', 0)} of {portal_summary.get('portals', 0)} portals readable; {portal_summary.get('blocked', 0)} need login or block bots"

    if previous and not any(entry["status"] == "ok" for entry in health):
        print("::warning::All RFP sources failed; keeping the previous snapshot.", file=sys.stderr)
        return 0
    cursors = dict(previous_payload.get("cursors") or {}) if isinstance(previous_payload, dict) else {}
    if find_tender_cursor:
        cursors["find_tender"] = find_tender_cursor
        if not find_tender_cursor.get("complete"):
            reason = find_tender_cursor.get("error") or "page budget reached"
            print(f"::warning::Find a Tender scanned to {find_tender_cursor['scanned_to']} ({reason}); the next run resumes from there.", file=sys.stderr)
    stamp = now.isoformat(timespec="seconds")
    merged = [{**item, "focus": relevance.focus(item.get("matched_terms") or [])} for item in merge_history(previous, items, since, today, stamp)]
    payload = {
        "generated_at": stamp,
        "lookback_days": args.days,
        "sources": health,
        "cursors": cursors,
        "count": len(merged),
        "items": merged,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {len(merged)} procurement notices to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
