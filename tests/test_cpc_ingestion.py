"""Tests for CPC market-data normalization."""

from typing import Any

from app.ingestion.cpc import (
    culture_candidates,
    normalize_payload,
    _extract_script_endpoint_hints,
    _same_site,
    normalize_records,
)


def test_normalize_long_market_records() -> None:
    records = [
        {
            "Marché": "Kara",
            "Produit": "Maïs",
            "Prix": "245",
            "Date": "30/09/2026",
            "Unité": "kg",
        },
    ]

    rows = normalize_records(
        records,
        "https://www.cpc-togo.com/",
    )

    assert len(rows) == 1
    assert rows[0].market_raw == "Kara"
    assert rows[0].product_raw == "Maïs"
    assert rows[0].price == 245
    assert rows[0].observed_at == "2026-09-30"
    assert rows[0].unit == "kg"
    assert rows[0].quality_status == "accepted"


def test_normalize_wide_market_records() -> None:
    records = [
        {
            "Marché": "Sokodé",
            "Maïs": "250",
            "Riz": "450",
            "Soja": "-",
            "Date": "29/09/2026",
        },
    ]

    rows = normalize_records(
        records,
        "https://www.cpc-togo.com/",
        unit_hint="kg",
    )

    assert len(rows) == 2
    products = {row.product_raw: row.price for row in rows}
    assert products == {"Maïs": 250, "Riz": 450}
    assert all(row.market_raw == "Sokodé" for row in rows)
    assert all(row.observed_at == "2026-09-29" for row in rows)


def test_record_hash_is_idempotent() -> None:
    record = {
        "Marché": "Kara",
        "Produit": "Maïs",
        "Prix": 245,
        "Date": "2026-09-30",
    }

    first = normalize_records(
        [record],
        "https://www.cpc-togo.com/",
        unit_hint="kg",
    )
    second = normalize_records(
        [record],
        "https://www.cpc-togo.com/",
        unit_hint="kg",
    )

    assert first[0].record_hash == second[0].record_hash


def test_wide_parser_ignores_numeric_locality_labels() -> None:
    records = [
        {
            "Region": "Centre",
            "Department": "MFOUNDI",
            "Borough": "YAOUNDE 2EME",
            "Locality": "Yaoundé",
            "Walk": "Marché 8ème",
            "Rice Paddy": "600",
            "Steamed Local Rice": "900",
            "Date": "04/08/2026",
        },
    ]

    rows = normalize_records(
        records,
        "https://simro-cmr.com/",
        unit_hint="kg",
    )

    products = {row.product_raw for row in rows}
    assert products == {"Rice Paddy", "Steamed Local Rice"}
    assert all(row.market_raw == "Marché 8ème" for row in rows)


def test_extract_script_endpoint_hints() -> None:
    script = """
    fetch('/api/prix?market=kara');
    axios.get("/ajax/marches");
    const ignored = "https://example.com/not-market";
    """

    hints = _extract_script_endpoint_hints(
        script,
        "https://www.cpc-togo.com/sim",
    )

    assert "https://www.cpc-togo.com/api/prix?market=kara" in hints
    assert "https://www.cpc-togo.com/ajax/marches" in hints


def test_same_site_accepts_subdomain() -> None:
    assert _same_site(
        "https://api.cpc-togo.com/prix",
        "cpc-togo.com",
    )
    assert not _same_site(
        "https://example.com/prix",
        "cpc-togo.com",
    )


def test_normalize_html_php_table_fragment() -> None:
    html = """
    <table>
      <tr>
        <th>Marché</th><th>Maïs</th><th>Soja</th><th>Date</th>
      </tr>
      <tr>
        <td>Marché de Kara</td><td>245</td><td>310</td>
        <td>30/09/2026</td>
      </tr>
    </table>
    """

    rows = normalize_payload(
        html,
        "text/html; charset=utf-8",
        "https://example.org/php_files/tableau_prix.php",
        unit_hint="kg",
    )

    assert len(rows) == 2
    assert {row.product_raw for row in rows} == {"Maïs", "Soja"}
    assert all(row.market_raw == "Marché de Kara" for row in rows)
    assert all(row.observed_at == "2026-09-30" for row in rows)


def test_wide_headers_preserve_retail_and_wholesale_dimension() -> None:
    records = [
        {
            "Marché": "Kara",
            "Maïs détail FCFA/kg": "260",
            "Maïs gros FCFA/kg": "225",
            "Date": "30/09/2026",
        },
    ]

    rows = normalize_records(
        records,
        "https://www.cpc-togo.com/prixproduit",
    )

    assert len(rows) == 2
    by_type = {row.price_type: row for row in rows}
    assert by_type["retail"].product_raw == "Maïs"
    assert by_type["wholesale"].product_raw == "Maïs"
    assert by_type["retail"].price == 260
    assert by_type["wholesale"].price == 225
    assert all(row.unit == "kg" for row in rows)


def test_date_collecte_is_the_observation_date() -> None:
    """SIM-CPC date son relevé dans `dateCollecte` ; sans elle, le robot
    inventait la date du jour et présentait un prix de janvier comme frais."""
    records = [
        {
            "marche": "Kaboli",
            "produit": "Maïs blanc",
            "prix": "113",
            "dateCollecte": "03/01/2026",
            "dateValidation": "2026-01-06 09:38",
            "dateEnregistrement": "2026-01-03 13:53",
            "region": "CENTRALE",
        },
    ]

    rows = normalize_records(records, "https://www.cpc-togo.com/", unit_hint="kg")

    assert len(rows) == 1
    assert rows[0].observed_at == "2026-01-03"
    assert rows[0].quality_status == "accepted"
    assert "missing_date" not in (rows[0].quality_reason or "")


def test_culture_candidates_use_subcategory_then_first_word() -> None:
    candidates = culture_candidates({
        "product_raw": "Maïs blanc",
        "raw_record": {"sousCategorie": "Maïs"},
    })

    assert candidates == ["maisblanc", "mais", "mais"]


def test_fetch_remaining_pages_merges_paginated_feed(monkeypatch) -> None:
    """L'API SIM-CPC pagine (500 sur 3 482) sans tri : lire la page 0 seule
    donnait les plus anciens relevés et ratait les récents."""
    import json

    from app.ingestion import cpc

    pages = {
        "1": {"content": [{"id": 2}], "totalPages": 3},
        "2": {"content": [{"id": 3}], "totalPages": 3},
    }
    requested: list[str] = []

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self._payload

    def fake_get(url, headers=None, timeout=None):
        page = url.split("page=")[1].split("&")[0]
        requested.append(page)
        return _Resp(pages[page])

    monkeypatch.setattr(cpc.requests, "get", fake_get)
    first = json.dumps({"content": [{"id": 1}], "totalPages": 3, "totalElements": 3})

    merged = json.loads(
        cpc.fetch_remaining_pages(
            "https://api.example/x?page=0&size=500", first, headers={}
        )
    )

    assert [r["id"] for r in merged["content"]] == [1, 2, 3]
    assert requested == ["1", "2"]


def test_fetch_remaining_pages_leaves_single_page_untouched() -> None:
    from app.ingestion.cpc import fetch_remaining_pages

    text = '{"content": [{"id": 1}], "totalPages": 1}'
    assert fetch_remaining_pages("https://api.example/x?page=0", text, headers={}) == text
    assert fetch_remaining_pages("https://api.example/x", "plain text", headers={}) == "plain text"



def test_pagination_from_cached_last_page_includes_first_page(
    monkeypatch: Any,
) -> None:
    """Starting from a cached last page must still collect page zero."""
    import json
    from urllib.parse import parse_qs, urlsplit

    from app.ingestion import cpc

    urls: list[int] = []

    class Response:
        """Small HTTP stub returning a single pagination page."""

        def __init__(self, n: int) -> None:
            self.n = n

        def raise_for_status(self) -> None:
            """Simulate a successful HTTP response."""

        def json(self) -> dict[str, Any]:
            """Return a valid CPC-style page."""
            return {"content": [{"id": self.n}], "totalPages": 3}

    def fake_get(url: str, **kwargs: Any) -> Response:
        """Capture requested page indexes without making HTTP requests."""
        del kwargs
        n = int(parse_qs(urlsplit(url).query)["page"][0])
        urls.append(n)
        return Response(n)

    monkeypatch.setattr(cpc.requests, "get", fake_get)
    first = json.dumps({"content": [{"id": 2}], "totalPages": 3})
    merged = json.loads(
        cpc.fetch_remaining_pages(
            "https://example.org/api?page=2&size=500",
            first,
            headers={},
        )
    )
    assert sorted(row["id"] for row in merged["content"]) == [0, 1, 2]
    assert urls == [0, 1]
    assert merged["pagesFetched"] == 3


def test_navigation_variants_only_switch_official_cpc_host() -> None:
    """Alternate hostname never modifies third-party URLs."""
    from app.ingestion.cpc import _navigation_variants

    assert _navigation_variants("https://www.cpc-togo.com/prixproduit") == [
        "https://www.cpc-togo.com/prixproduit",
        "https://cpc-togo.com/prixproduit",
    ]
    assert _navigation_variants("https://example.org/prixproduit") == [
        "https://example.org/prixproduit",
    ]


def test_navigation_recovers_after_domcontentloaded_timeout() -> None:
    """Document load timeouts after commit must not abort discovery."""
    import asyncio

    from app.ingestion.cpc import _navigate_cpc

    class FakePage:
        """Playwright-like page whose DOM load never completes."""

        def __init__(self) -> None:
            self.committed = False

        async def goto(
            self, url: str, wait_until: str, timeout: int
        ) -> None:
            """Simulate immediate document commit."""
            del url, timeout
            assert wait_until == "commit"
            self.committed = True

        async def wait_for_load_state(
            self, state: str, timeout: int
        ) -> None:
            """Simulate a page with blocked DOMContentLoaded."""
            del state, timeout
            raise TimeoutError("simulated slow DOM")

    page = FakePage()
    asyncio.run(
        _navigate_cpc(page, "https://www.cpc-togo.com/prixproduit")
    )
    assert page.committed


class _UnreachableThenUpPage:
    """Playwright-like page whose server answers only from a given call."""

    def __init__(self, answer_from_call: int) -> None:
        self.answer_from_call = answer_from_call
        self.calls: list[str] = []

    async def goto(self, url: str, wait_until: str, timeout: int) -> None:
        """Time out until the server answers, like an unreachable CPC host."""
        del timeout
        assert wait_until == "commit"
        self.calls.append(url)
        if len(self.calls) < self.answer_from_call:
            raise TimeoutError("simulated: no response")

    async def wait_for_load_state(self, state: str, timeout: int) -> None:
        """Document loads normally once the server answers."""
        del state, timeout


def test_navigation_retries_a_later_round_when_cpc_is_down(
    monkeypatch,
) -> None:
    """Both hosts down in round 1, server back in round 2: no failure."""
    import asyncio

    from app.ingestion import cpc

    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(cpc.asyncio, "sleep", fake_sleep)
    page = _UnreachableThenUpPage(answer_from_call=3)
    asyncio.run(
        cpc._navigate_cpc(
            page,
            "https://www.cpc-togo.com/prixproduit",
            retry_delays_s=(60.0, 180.0),
        ),
    )
    assert page.calls == [
        "https://www.cpc-togo.com/prixproduit",
        "https://cpc-togo.com/prixproduit",
        "https://www.cpc-togo.com/prixproduit",
    ]
    assert slept == [60.0]


def test_navigation_still_fails_when_cpc_stays_down(monkeypatch) -> None:
    """A lasting outage is reported, with every round in the message."""
    import asyncio

    import pytest

    from app.ingestion import cpc

    async def fake_sleep(delay: float) -> None:
        del delay

    monkeypatch.setattr(cpc.asyncio, "sleep", fake_sleep)
    page = _UnreachableThenUpPage(answer_from_call=99)
    with pytest.raises(RuntimeError, match=r"3 round\(s\)") as err:
        asyncio.run(
            cpc._navigate_cpc(
                page,
                "https://www.cpc-togo.com/prixproduit",
                retry_delays_s=(60.0, 180.0),
            ),
        )
    assert len(page.calls) == 6
    assert "round 3: https://cpc-togo.com/prixproduit" in str(err.value)


def test_navigation_without_retry_delays_tries_one_round(monkeypatch) -> None:
    """Secondary page probes keep a single round, so they stay fast."""
    import asyncio

    import pytest

    from app.ingestion import cpc

    async def fake_sleep(delay: float) -> None:
        raise AssertionError(f"unexpected sleep {delay}")

    monkeypatch.setattr(cpc.asyncio, "sleep", fake_sleep)
    page = _UnreachableThenUpPage(answer_from_call=99)
    with pytest.raises(RuntimeError, match=r"1 round\(s\)"):
        asyncio.run(
            cpc._navigate_cpc(page, "https://www.cpc-togo.com/prixproduit"),
        )
    assert len(page.calls) == 2


def test_navigation_outage_raises_source_unavailable(monkeypatch) -> None:
    """An unreachable site raises the dedicated outage error."""
    import asyncio

    import pytest

    from app.ingestion import cpc

    async def fake_sleep(delay: float) -> None:
        del delay

    monkeypatch.setattr(cpc.asyncio, "sleep", fake_sleep)
    page = _UnreachableThenUpPage(answer_from_call=99)
    with pytest.raises(cpc.CpcSourceUnavailable):
        asyncio.run(
            cpc._navigate_cpc(
                page,
                "https://www.cpc-togo.com/prixproduit",
                retry_delays_s=(60.0,),
            ),
        )


def test_hours_since_reads_supabase_timestamps() -> None:
    """Supabase timestamps, with or without fractions, give the right age."""
    from datetime import datetime, timezone

    from app.ingestion.cpc import hours_since

    now = datetime(2026, 12, 20, 13, 0, tzinfo=timezone.utc)
    assert hours_since("2026-12-20T05:00:00+00:00", now) == 8.0
    assert round(hours_since("2026-12-20T05:07:07.79387+00:00", now), 2) == (
        7.88
    )
    assert hours_since("2026-12-19T13:00:00Z", now) == 24.0
    assert hours_since("2026-12-20T12:00:00", now) == 1.0


def test_short_outage_is_a_warning_and_lasting_outage_fails() -> None:
    """Only a lasting outage, or no history at all being stale, fails."""
    from app.ingestion.cpc import source_outage_exit_code

    assert source_outage_exit_code(8.0, 72.0) == 0
    assert source_outage_exit_code(72.0, 72.0) == 0
    assert source_outage_exit_code(72.5, 72.0) == 4
    assert source_outage_exit_code(None, 72.0) == 0
