from __future__ import annotations

from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
import os
import re
import time
from xml.etree import ElementTree

import httpx

from src.fetchers.base import BaseFetcher, FetchWindow
from src.fetchers.http import RETRYABLE_STATUS_CODES
from src.fetchers.http import UpstreamUnavailableError
from src.fetchers.http import parse_retry_after_seconds


OAI_NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "arxiv": "http://arxiv.org/OAI/arXiv/",
}
MODERN_ARXIV_ID_RE = re.compile(r"^(\d{2})(\d{2})\.\d{4,5}(?:v\d+)?$")


class ArxivFetcher(BaseFetcher):
    source_name = "arxiv"
    base_url = "https://oaipmh.arxiv.org"
    page_delay_seconds = 10.0
    max_pages = 30
    max_record_age_days = 30
    request_attempts = 5
    fetch_budget_seconds = 20 * 60

    def fetch(self, window: FetchWindow) -> list[dict[str, object]]:
        reference_date = _to_utc_date(window.end)
        params: dict[str, str] = {
            "verb": "ListRecords",
            "metadataPrefix": "arXiv",
            "from": _format_oai_date(window.start),
            "until": _format_oai_date(window.end),
        }
        entries: list[dict[str, object]] = []
        seen_tokens: set[str] = set()

        deadline = time.monotonic() + self.fetch_budget_seconds
        with httpx.Client(
            base_url=self.base_url,
            headers={"User-Agent": _build_user_agent()},
        ) as client:
            for page in range(1, self.max_pages + 1):
                if page > 1 and self.page_delay_seconds > 0:
                    time.sleep(self.page_delay_seconds)
                root = self._fetch_oai_page_xml(
                    client, params=params, page=page, deadline=deadline
                )
                batch, next_token = _parse_oai_page(
                    root,
                    reference_date=reference_date,
                    max_record_age_days=self.max_record_age_days,
                )
                entries.extend(batch)
                if not next_token:
                    break
                if next_token in seen_tokens:
                    raise UpstreamUnavailableError(
                        f"arxiv OAI-PMH returned repeated resumptionToken page={page}"
                    )
                seen_tokens.add(next_token)
                params = {
                    "verb": "ListRecords",
                    "resumptionToken": next_token,
                }
            else:
                raise UpstreamUnavailableError(
                    f"arxiv OAI-PMH exceeded max_pages={self.max_pages}"
                )

        return entries

    def _fetch_oai_page_xml(
        self,
        client: httpx.Client,
        *,
        params: dict[str, str],
        page: int,
        deadline: float,
    ) -> ElementTree.Element:
        # Share one retry budget across transport, HTTP and malformed responses.
        for attempt in range(1, self.request_attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamUnavailableError(f"arxiv fetch budget exhausted page={page}")
            delay = min(30 * 2 ** (attempt - 1), 300)
            try:
                response = client.get(
                    "/oai", params=params,
                    timeout=httpx.Timeout(min(15, remaining), read=min(120, remaining)),
                )
                response.raise_for_status()
                return ElementTree.fromstring(response.text)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status not in RETRYABLE_STATUS_CODES:
                    raise
                reason = f"HTTP_{status}"
                retry_after = parse_retry_after_seconds(exc.response.headers.get("retry-after"))
                if retry_after is not None:
                    # Never shorten an upstream cooldown to fit our budget.
                    delay = max(self.page_delay_seconds, retry_after)
                elif status in {429, 503}:
                    delay = min(2 * delay, 300)
                error = exc
            except httpx.TransportError as exc:
                reason = type(exc).__name__
                error = exc
            except ElementTree.ParseError:
                reason = "invalid_xml"
                error = UpstreamUnavailableError(f"arxiv OAI-PMH invalid XML page={page}")

            retry = attempt < self.request_attempts and time.monotonic() + delay < deadline
            print(
                f"[arxiv] page={page} attempt={attempt} error={reason} "
                f"retry_in_seconds={delay if retry else 'none'}",
                flush=True,
            )
            if not retry:
                raise error
            time.sleep(delay)
        raise UpstreamUnavailableError(f"arxiv OAI-PMH failed page={page}")


def _parse_oai_page(
    root: ElementTree.Element,
    *,
    reference_date: date,
    max_record_age_days: int,
) -> tuple[list[dict[str, object]], str | None]:
    error = root.find("oai:error", OAI_NS)
    if error is not None:
        code = (error.attrib.get("code") or "unknown").strip()
        if code == "noRecordsMatch":
            return [], None
        raise UpstreamUnavailableError(f"arxiv OAI-PMH error code={code}")

    list_records = root.find("oai:ListRecords", OAI_NS)
    if list_records is None:
        raise UpstreamUnavailableError("arxiv OAI-PMH response missing ListRecords")

    entries: list[dict[str, object]] = []
    for record in list_records.findall("oai:record", OAI_NS):
        header = record.find("oai:header", OAI_NS)
        if header is None or header.attrib.get("status") == "deleted":
            continue
        metadata = record.find("oai:metadata/arxiv:arXiv", OAI_NS)
        if metadata is None:
            continue

        arxiv_id = metadata.findtext("arxiv:id", default="", namespaces=OAI_NS).strip()
        if not arxiv_id:
            continue
        created = metadata.findtext("arxiv:created", default="", namespaces=OAI_NS).strip()
        if not _is_recent_arxiv_record(
            arxiv_id=arxiv_id,
            created=created,
            reference_date=reference_date,
            max_age_days=max_record_age_days,
        ):
            continue

        datestamp = header.findtext("oai:datestamp", default="", namespaces=OAI_NS).strip()
        updated = metadata.findtext("arxiv:updated", default="", namespaces=OAI_NS).strip()
        categories = metadata.findtext("arxiv:categories", default="", namespaces=OAI_NS).split()
        primary_category = categories[0] if categories else None
        doi_tokens = metadata.findtext("arxiv:doi", default="", namespaces=OAI_NS).split()
        doi = doi_tokens[0] if doi_tokens else None
        authors = _parse_oai_authors(metadata)
        url = f"https://arxiv.org/abs/{arxiv_id}"

        entries.append(
            {
                "id": url,
                "arxiv_id": arxiv_id,
                "title": _clean_text(metadata.findtext("arxiv:title", default="", namespaces=OAI_NS)),
                "summary": _clean_text(metadata.findtext("arxiv:abstract", default="", namespaces=OAI_NS)),
                "authors": authors,
                "published": created or datestamp,
                "updated": updated or datestamp,
                "datestamp": datestamp or None,
                "primary_category": primary_category,
                "categories": categories,
                "doi": doi,
                "url": url,
            }
        )

    resumption = list_records.find("oai:resumptionToken", OAI_NS)
    next_token = resumption.text.strip() if resumption is not None and resumption.text else None
    return entries, next_token or None


def _parse_oai_authors(metadata: ElementTree.Element) -> list[str]:
    authors: list[str] = []
    for author in metadata.findall("arxiv:authors/arxiv:author", OAI_NS):
        forenames = _clean_text(author.findtext("arxiv:forenames", default="", namespaces=OAI_NS))
        keyname = _clean_text(author.findtext("arxiv:keyname", default="", namespaces=OAI_NS))
        suffix = _clean_text(author.findtext("arxiv:suffix", default="", namespaces=OAI_NS))
        full_name = " ".join(part for part in (forenames, keyname, suffix) if part).strip()
        if full_name:
            authors.append(full_name)
    return authors


def _is_recent_arxiv_record(
    *,
    arxiv_id: str,
    created: str,
    reference_date: date,
    max_age_days: int,
) -> bool:
    cutoff = reference_date - timedelta(days=max_age_days)
    created_date = _parse_iso_date(created)
    if created_date is None or created_date < cutoff:
        return False

    match = MODERN_ARXIV_ID_RE.match(arxiv_id)
    if not match:
        # Exclude legacy pre-2007 archive/YYMMNNN back-catalog updates.
        return False
    id_year = 2000 + int(match.group(1))
    id_month = int(match.group(2))
    if not (1 <= id_month <= 12):
        return False
    return (id_year, id_month) >= (cutoff.year, cutoff.month)


def _parse_iso_date(value: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _build_user_agent() -> str:
    contact = (
        os.environ.get("ARXIV_MAILTO", "").strip()
        or os.environ.get("CROSSREF_MAILTO", "").strip()
    )
    if contact:
        return f"zotwatch-public-harvester/0.1 (+mailto:{contact})"
    return "zotwatch-public-harvester/0.1"


def _clean_text(value: str) -> str:
    return " ".join(value.split()).strip()


def _to_utc_date(value: datetime | None) -> date:
    if value is None:
        value = datetime.now(UTC)
    return value.astimezone(UTC).date()


def _format_oai_date(value: datetime | None) -> str:
    return _to_utc_date(value).isoformat()
