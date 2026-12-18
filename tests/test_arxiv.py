from __future__ import annotations

from datetime import UTC
from datetime import datetime
import os
import unittest
from unittest.mock import patch

import httpx

from src.fetchers.arxiv import ArxivFetcher
from src.fetchers.base import FetchWindow
from src.fetchers.http import UpstreamUnavailableError
from src.jobs import harvest_all
import test_crossref_h1 as h1
import test_h2 as h2


WINDOW = FetchWindow(
    start=datetime(2026, 12, 3, tzinfo=UTC),
    end=datetime(2026, 12, 4, tzinfo=UTC),
)


def oai_response(records_xml: str, *, resumption_token: str | None = None) -> str:
    token_xml = (
        f"<resumptionToken>{resumption_token}</resumptionToken>"
        if resumption_token is not None
        else "<resumptionToken/>"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
        "<ListRecords>"
        f"{records_xml}"
        f"{token_xml}"
        "</ListRecords>"
        "</OAI-PMH>"
    )


def oai_record(
    *,
    arxiv_id: str,
    created: str,
    datestamp: str = "2026-12-04",
    updated: str = "2026-12-04",
    title: str = "Sample Paper",
    abstract: str = "Sample abstract.",
    categories: str = "cs.AI cs.LG",
    doi: str | None = None,
    authors_xml: str = "<author><keyname>Fan</keyname><forenames>Yongbo</forenames></author>",
) -> str:
    doi_xml = f"<doi>{doi}</doi>" if doi else ""
    return (
        "<record>"
        f"<header><identifier>oai:arXiv.org:{arxiv_id}</identifier><datestamp>{datestamp}</datestamp></header>"
        "<metadata>"
        '<arXiv xmlns="http://arxiv.org/OAI/arXiv/">'
        f"<id>{arxiv_id}</id>"
        f"<created>{created}</created>"
        f"<updated>{updated}</updated>"
        f"<authors>{authors_xml}</authors>"
        f"<title>{title}</title>"
        f"<categories>{categories}</categories>"
        f"{doi_xml}"
        f"<abstract>{abstract}</abstract>"
        "</arXiv>"
        "</metadata>"
        "</record>"
    )


class ArxivOaiFetcherTests(unittest.TestCase):
    def fetch_with(self, handler, *, env: dict[str, str] | None = None, window: FetchWindow = WINDOW):
        transport = httpx.MockTransport(handler)
        real_client = httpx.Client
        sleeps: list[float] = []
        with patch.dict(os.environ, env or {"CROSSREF_MAILTO": "ops@example.org"}, clear=True), patch(
            "src.fetchers.arxiv.httpx.Client",
            side_effect=lambda **kwargs: real_client(transport=transport, **kwargs),
        ), patch("src.fetchers.arxiv.time.sleep", side_effect=sleeps.append), patch(
            "src.fetchers.http.time.sleep", side_effect=sleeps.append
        ):
            rows = ArxivFetcher().fetch(window)
        return rows, sleeps

    def test_paginates_resumption_token_with_polite_delay_and_filters_back_catalog(self):
        requests: list[tuple[dict[str, str], str]] = []
        page1_records = "".join(
            [
                '<record><header status="deleted"><identifier>oai:arXiv.org:2612.00001</identifier>'
                "<datestamp>2026-12-04</datestamp></header></record>",
                oai_record(arxiv_id="1501.00064", created="2015-07-19", title="Old revision"),
                oai_record(arxiv_id="1512.06469", created="2026-12-03", title="Backfilled old ID"),
                oai_record(arxiv_id="hep-th/0501234", created="2026-12-03", title="Legacy archive ID"),
                oai_record(
                    arxiv_id="2612.00070",
                    created="2026-11-30",
                    title="Cross-month   New\nPaper",
                    abstract="Line one\nLine two",
                    categories="physics.app-ph cond-mat.mtrl-sci",
                    doi="10.1000/first 10.1000/second",
                    authors_xml=(
                        "<author><keyname>Smith</keyname><forenames>Jane</forenames><suffix>Jr.</suffix></author>"
                        "<author><keyname>ATLAS Collaboration</keyname></author>"
                    ),
                ),
            ]
        )
        page2_records = oai_record(
            arxiv_id="2612.00123",
            created="2026-12-04",
            title="Second Page Paper",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            params = dict(request.url.params)
            requests.append((params, request.headers.get("user-agent", "")))
            if len(requests) == 1:
                return httpx.Response(200, text=oai_response(page1_records, resumption_token="tok-2"))
            return httpx.Response(200, text=oai_response(page2_records))

        rows, sleeps = self.fetch_with(handler)
        self.assertEqual(len(requests), 2)
        self.assertEqual(
            requests[0][0],
            {
                "verb": "ListRecords",
                "metadataPrefix": "arXiv",
                "from": "2026-12-03",
                "until": "2026-12-04",
            },
        )
        self.assertEqual(requests[1][0], {"verb": "ListRecords", "resumptionToken": "tok-2"})
        self.assertIn("zotwatch-public-harvester/0.1 (+mailto:ops@example.org)", requests[0][1])
        self.assertEqual(sleeps, [10.0])

        self.assertEqual([row["arxiv_id"] for row in rows], ["2612.00070", "2612.00123"])
        first = rows[0]
        self.assertEqual(first["title"], "Cross-month New Paper")
        self.assertEqual(first["summary"], "Line one Line two")
        self.assertEqual(first["authors"], ["Jane Smith Jr.", "ATLAS Collaboration"])
        self.assertEqual(first["primary_category"], "physics.app-ph")
        self.assertEqual(first["categories"], ["physics.app-ph", "cond-mat.mtrl-sci"])
        self.assertEqual(first["doi"], "10.1000/first")
        self.assertEqual(first["url"], "https://arxiv.org/abs/2612.00070")

    def test_no_records_match_returns_empty_list(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
            '<error code="noRecordsMatch">Empty</error>'
            "</OAI-PMH>"
        )
        rows, sleeps = self.fetch_with(lambda _req: httpx.Response(200, text=xml))
        self.assertEqual(rows, [])
        self.assertEqual(sleeps, [])

    def test_other_oai_error_raises_without_leaking_xml(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
            '<error code="badResumptionToken">secret internal detail</error>'
            "</OAI-PMH>"
        )
        with self.assertRaises(UpstreamUnavailableError) as raised:
            self.fetch_with(lambda _req: httpx.Response(200, text=xml))
        self.assertIn("badResumptionToken", str(raised.exception))
        self.assertNotIn("secret internal detail", str(raised.exception))

    def test_retries_429_respecting_retry_after_and_retries_read_error_and_bad_xml(self):
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(429, headers={"Retry-After": "12"})
            if calls == 2:
                raise httpx.ReadError("stream interrupted")
            if calls == 3:
                return httpx.Response(200, text="<OAI-PMH><truncated")
            return httpx.Response(
                200,
                text=oai_response(oai_record(arxiv_id="2612.00099", created="2026-12-04")),
            )

        rows, sleeps = self.fetch_with(handler)
        self.assertEqual(calls, 4)
        self.assertEqual(len(rows), 1)
        self.assertEqual(sleeps[0], 12.0)

    def test_rate_limit_and_timeout_retry_only_current_page(self):
        requests = []

        def handler(request):
            requests.append(dict(request.url.params))
            self.assertEqual(request.extensions["timeout"]["read"], 120)
            if len(requests) == 1:
                return httpx.Response(200, text=oai_response("", resumption_token="private"))
            if len(requests) == 2:
                return httpx.Response(429)
            if len(requests) == 3:
                raise httpx.ReadTimeout("private")
            return httpx.Response(200, text=oai_response(""))

        with patch("builtins.print") as log:
            _, sleeps = self.fetch_with(handler)
        self.assertEqual(sleeps, [10, 60, 60])
        self.assertEqual(requests[1:], [{"verb": "ListRecords", "resumptionToken": "private"}] * 3)
        self.assertNotIn("private", str(log.call_args_list))

    def test_long_retry_after_is_respected_or_stops_without_retry(self):
        responses = iter([
            httpx.Response(429, headers={"Retry-After": "180"}),
            httpx.Response(200, text=oai_response("")),
        ])
        _, sleeps = self.fetch_with(lambda request: next(responses))
        self.assertEqual(sleeps, [180])
        responses = iter([httpx.Response(429, headers={"Retry-After": "3600"})])
        with self.assertRaises(httpx.HTTPStatusError):
            self.fetch_with(lambda request: next(responses))

    def test_repeated_resumption_token_raises(self):
        page_xml = oai_response(
            oai_record(arxiv_id="2612.00099", created="2026-12-04"),
            resumption_token="same-token",
        )
        with self.assertRaises(UpstreamUnavailableError):
            self.fetch_with(lambda _req: httpx.Response(200, text=page_xml))


class ArxivHarvestOrchestrationTests(unittest.TestCase):
    def test_recent_cursor_uses_one_day_overlap_and_stale_cursor_is_clamped_to_seven_days(self):
        observed_windows: list[FetchWindow] = []

        class FixedEnd(datetime):
            @classmethod
            def now(cls, tz=None):
                target = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
                return target if tz is not None else target.replace(tzinfo=None)

        def fake_fetch(_self, window: FetchWindow):
            observed_windows.append(window)
            return [
                {
                    "id": "https://arxiv.org/abs/2612.00070",
                    "arxiv_id": "2612.00070",
                    "title": "Test Paper",
                    "summary": "Abstract",
                    "authors": ["Jane Doe"],
                    "published": "2026-12-06",
                    "updated": "2026-12-07",
                    "datestamp": "2026-12-07",
                    "primary_category": "cs.AI",
                    "categories": ["cs.AI", "cs.LG"],
                    "doi": "https://doi.org/10.1234/ARXIV.TEST",
                    "url": "https://arxiv.org/abs/2612.00070",
                }
            ]

        # 1. Recent cursor (6 hours old) overlaps by 1 day.
        db_recent = h2.MultiSourceDatabase()
        db_recent.cursors[("arxiv", "updated_from")] = "2026-12-07T06:00:00Z"
        with patch.object(harvest_all, "datetime", FixedEnd), patch.object(
            ArxivFetcher, "fetch", fake_fetch
        ):
            harvest_all._run_arxiv_harvest(client=db_recent, fetcher=ArxivFetcher(), cursor_key="updated_from")
        self.assertEqual(observed_windows[0].start, datetime(2026, 12, 6, 12, 0, tzinfo=UTC))
        self.assertEqual(observed_windows[0].end, datetime(2026, 12, 7, 12, 0, tzinfo=UTC))
        self.assertEqual(db_recent.cursors[("arxiv", "updated_from")], "2026-12-07T12:00:00Z")
        saved = db_recent.works[("arxiv", "2612.00070")]
        self.assertEqual(saved["canonical_doi"], "10.1234/arxiv.test")
        self.assertEqual(saved["extra_json"]["categories"], ["cs.AI", "cs.LG"])
        self.assertEqual(saved["extra_json"]["datestamp"], "2026-12-07")

        # 2. Stale cursor (30 days old) is clamped to 7 days.
        db_stale = h2.MultiSourceDatabase()
        db_stale.cursors[("arxiv", "updated_from")] = "2026-11-01T00:00:00Z"
        with patch.object(harvest_all, "datetime", FixedEnd), patch.object(
            ArxivFetcher, "fetch", fake_fetch
        ):
            harvest_all._run_arxiv_harvest(client=db_stale, fetcher=ArxivFetcher(), cursor_key="updated_from")
        self.assertEqual(observed_windows[1].start, datetime(2026, 11, 30, 12, 0, tzinfo=UTC))
        self.assertEqual(db_stale.runs[0]["window_start"], "2026-11-30T12:00:00Z")

    def test_http_status_error_records_status_code_without_leaking_body(self):
        db = h2.MultiSourceDatabase()
        db.cursors[("arxiv", "updated_from")] = "2026-12-01T02:03:22Z"
        request = httpx.Request("GET", "https://oaipmh.arxiv.org/oai?secret=token")
        response = httpx.Response(429, request=request, text="<html>private rate limit body</html>")
        error = httpx.HTTPStatusError("429 error", request=request, response=response)

        with patch.object(harvest_all, "datetime", h1.FixedDatetime), patch.object(
            ArxivFetcher, "fetch", side_effect=error
        ):
            with self.assertRaises(httpx.HTTPStatusError):
                harvest_all._run_arxiv_harvest(client=db, fetcher=ArxivFetcher(), cursor_key="updated_from")

        self.assertEqual(db.runs[0]["status"], "failed")
        self.assertEqual(db.runs[0]["error_summary"], "HTTPStatusError:429")
        self.assertNotIn("private rate limit body", str(db.runs[0]["error_summary"]))
        self.assertNotIn("secret", str(db.runs[0]["error_summary"]))
        self.assertEqual(db.cursors[("arxiv", "updated_from")], "2026-12-01T02:03:22Z")


if __name__ == "__main__":
    unittest.main()
