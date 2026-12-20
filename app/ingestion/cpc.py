"""CPC-Togo market data acquisition and normalization.

This module implements a layered ingestion strategy:
1. Discover the browser/XHR data source with Playwright.
2. Reuse the discovered endpoint directly when possible.
3. Fall back to DOM table extraction when the endpoint is opaque.
4. Normalize both long and wide market-price tables into one observation model.

No undocumented endpoint is hard-coded. The discovery report is treated as runtime
metadata because CPC may change its front-end implementation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from html.parser import HTMLParser
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import requests


PRICE_WORDS = {"prix", "price", "montant", "valeur", "value", "cout", "coût"}
MARKET_WORDS = {
    "marche",
    "marché",
    "market",
    "walk",
    "pointvente",
    "point_vente",
}
PRODUCT_WORDS = {"produit", "product", "culture", "denree", "denrée", "speculation"}
# « dateCollecte » est la date du relevé sur le terrain (SIM-CPC). Les dates
# d'enregistrement ou de validation viennent plus tard et ne sont PAS celles du prix.
DATE_WORDS = {
    "date",
    "jour",
    "observedat",
    "observed_at",
    "createdat",
    "created_at",
    "datecollecte",
    "datedecollecte",
    "datecollection",
}
UNIT_WORDS = {"unite", "unité", "unit", "conditionnement"}
CURRENCY_WORDS = {"devise", "currency", "monnaie"}
PRICE_TYPE_WORDS = {"typeprix", "type_prix", "pricetype", "price_type", "niveau", "vente"}
META_HEADERS = {
    "region", "région", "prefecture", "préfecture", "departement", "département",
    "commune", "arrondissement", "localite", "localité", "village",
    "zone", "source", "observations", "observation", "rang",
    "department", "departement", "département", "borough",
    "arrondissement", "district", "walk", "marche", "marché", "market",
}


def _norm(value: Any) -> str:
    text = "" if value is None else str(value)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _money(value: Any) -> float | None:
    """Parse a price cell without turning locality labels into numbers.

    A naive parser would incorrectly read values such as "YAOUNDE 2EME" or
    "Marché 8ème" as prices. After removing known currency/unit tokens, the
    remaining value must be strictly numeric.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    if not text or text in {"-", "—", "–", "n/a", "N/A", "null", "None"}:
        return None

    cleaned = text.replace("\u00a0", " ")
    cleaned = re.sub(
        r"(?i)\b(?:f\s*cfa|fcfa|cfa)\b",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"(?i)(?:/\s*)?(?:kg|kilogrammes?|kilos?)\b",
        "",
        cleaned,
    )
    cleaned = cleaned.replace(" ", "")

    if re.search(r"[A-Za-zÀ-ÿ]", cleaned):
        return None

    if cleaned.count(",") == 1 and cleaned.count(".") == 0:
        cleaned = cleaned.replace(",", ".")
    elif cleaned.count(",") > 1 and cleaned.count(".") == 0:
        cleaned = cleaned.replace(",", "")

    if not re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        return None

    try:
        return float(cleaned)
    except ValueError:
        return None


def _first_key(record: dict[str, Any], aliases: set[str]) -> str | None:
    for key in record:
        if _norm(key) in {_norm(x) for x in aliases}:
            return key
    return None


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidates = (
        "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d",
        "%d/%m/%y", "%d-%m-%y", "%Y-%m-%dT%H:%M:%S",
    )
    for fmt in candidates:
        try:
            dt = datetime.strptime(text[:19], fmt)
            return dt.date().isoformat()
        except ValueError:
            pass
    # Already ISO-ish with timezone.
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


def culture_candidates(row: dict[str, Any]) -> list[str]:
    """Noms normalisés sous lesquels chercher la culture, du plus précis au plus large.

    SIM-CPC publie « Maïs blanc », « Riz paddy »… alors que la table `cultures`
    porte « Mais », « Riz ». On essaie le nom complet, la sous-catégorie fournie
    par la source, puis le premier mot.
    """
    raw = row.get("raw_record") or {}
    product = str(row.get("product_raw") or "")
    names = [product]
    if isinstance(raw, dict):
        names.append(str(raw.get("sousCategorie") or ""))
    words = product.split()
    if words:
        names.append(words[0])
    return [_norm(name) for name in names if name]


def _hash_record(*parts: Any) -> str:
    payload = "|".join("" if p is None else str(p).strip() for p in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class EndpointCandidate:
    url: str
    method: str = "GET"
    content_type: str = ""
    status: int = 0
    score: int = 0
    request_post_data: str | None = None
    sample: str = ""
    reason: list[str] = field(default_factory=list)
    source_page: str | None = None
    discovered_via: str = "network"


@dataclass
class DiscoveryReport:
    source_url: str
    discovered_at: str
    page_title: str = ""
    page_url: str = ""
    candidates: list[EndpointCandidate] = field(default_factory=list)
    dom_tables: list[dict[str, Any]] = field(default_factory=list)
    resource_urls: list[str] = field(default_factory=list)
    visited_pages: list[str] = field(default_factory=list)
    script_endpoint_hints: list[str] = field(default_factory=list)
    unit_hint: str | None = None
    currency_hint: str = "FCFA"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["candidates"] = [asdict(c) for c in self.candidates]
        return data


@dataclass
class MarketObservation:
    source: str
    source_url: str
    market_raw: str
    product_raw: str
    observed_at: str
    price: float
    unit: str = "unknown"
    currency: str = "FCFA"
    price_type: str = "unknown"
    region_raw: str | None = None
    locality_raw: str | None = None
    raw_record: dict[str, Any] = field(default_factory=dict)
    unit_inferred: bool = False
    quality_score: float = 1.0
    quality_status: str = "accepted"
    quality_reason: str | None = None

    @property
    def record_hash(self) -> str:
        return _hash_record(
            self.source,
            self.market_raw,
            self.product_raw,
            self.observed_at,
            self.price,
            self.unit,
            self.price_type,
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["record_hash"] = self.record_hash
        return data


def _score_candidate(url: str, content_type: str, text: str) -> tuple[int, list[str]]:
    score = 0
    reasons: list[str] = []
    normalized_url = _norm(url)
    normalized_body = _norm(text[:12000])

    for word, pts in (
        ("prix", 4),
        ("price", 4),
        ("marche", 3),
        ("market", 3),
        ("produit", 2),
        ("tableau", 3),
        ("phpfiles", 3),
        ("data", 1),
        ("api", 2),
        ("ajax", 1),
    ):
        if word in normalized_url:
            score += pts
            reasons.append(f"url:{word}")

    if "json" in content_type.lower():
        score += 6
        reasons.append("content-type:json")
    if "csv" in content_type.lower():
        score += 5
        reasons.append("content-type:csv")

    body_hits = 0
    for word in ("prix", "price", "marche", "market", "produit", "product", "date"):
        if word in normalized_body:
            body_hits += 1
    if body_hits:
        score += min(body_hits * 2, 10)
        reasons.append(f"body-keywords:{body_hits}")

    try:
        payload = json.loads(text)
        score += 3
        reasons.append("valid-json")
        if _find_record_lists(payload):
            score += 8
            reasons.append("record-list")
    except Exception:
        pass

    return score, reasons



def _same_site(candidate_url: str, root_host: str) -> bool:
    host = urlparse(candidate_url).netloc.lower().removeprefix("www.")
    return host == root_host or host.endswith("." + root_host)


def _market_relevance(text: str) -> int:
    value = _norm(text)
    score = 0
    for token, weight in (
        ("sim", 3),
        ("prix", 5),
        ("price", 5),
        ("marche", 5),
        ("market", 5),
        ("agric", 2),
        ("produit", 2),
        ("culture", 2),
        ("cours", 2),
    ):
        if token in value:
            score += weight
    return score



def _safe_endpoint_hint(candidate_url: str, root_host: str) -> bool:
    """Allow relevant public reporting backends while excluding tracking/CDNs."""
    parsed = urlparse(candidate_url)
    host = parsed.netloc.lower().removeprefix("www.")
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    if _same_site(candidate_url, root_host):
        return True

    blocked = (
        "google-analytics.com",
        "googletagmanager.com",
        "gstatic.com",
        "googleapis.com",
        "facebook.com",
        "doubleclick.net",
        "jsdelivr.net",
        "cdnjs.cloudflare.com",
        "unpkg.com",
        "sentry.io",
        "hotjar.com",
    )
    if any(host == item or host.endswith("." + item) for item in blocked):
        return False

    return _market_relevance(candidate_url) >= 5

def _extract_script_endpoint_hints(script_text: str, base_url: str) -> list[str]:
    """Extract likely public data endpoints embedded in front-end JavaScript."""
    if not script_text:
        return []

    patterns = [
        r"""fetch\s*\(\s*["']([^"']+)["']""",
        r"""axios\.(?:get|post|request)\s*\(\s*["']([^"']+)["']""",
        r"""\$\.(?:get|getJSON|post)\s*\(\s*["']([^"']+)["']""",
        r"""url\s*:\s*["']([^"']+)["']""",
        r"""["']([^"']*(?:/api/|/ajax/|prix|price|marche|market)[^"']*)["']""",
    ]
    found: list[str] = []
    for pattern in patterns:
        for match in re.findall(pattern, script_text, re.I):
            value = str(match).strip()
            if not value or value.startswith(("data:", "javascript:", "#")):
                continue
            if ("$" + "{") in value or "{{" in value:
                continue
            absolute = urljoin(base_url, value)
            parsed = urlparse(absolute)
            if parsed.scheme in {"http", "https"}:
                found.append(absolute)
    return list(dict.fromkeys(found))



class CpcSourceUnavailable(RuntimeError):
    """The CPC website did not answer on any host, in any round.

    Raised only for an outage of the source itself, never for a parsing or
    code error, so the caller can treat it as an expected, temporary event.
    """


# Without any successful ingestion for this long, an outage is reported as a
# failure: a short outage is expected, a lasting one needs a person.
DEFAULT_STALE_ALERT_HOURS = 72.0


def hours_since(timestamp: str, now: datetime) -> float:
    """Hours elapsed since an ISO-8601 timestamp (Supabase format)."""
    text = timestamp.strip().replace("Z", "+00:00")
    match = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", text)
    if match:
        # Python 3.10 only accepts 3 or 6 fractional digits.
        fraction = match.group(2) or ""
        if fraction:
            fraction = fraction[:7].ljust(7, "0")
        text = match.group(1) + fraction + match.group(3)
    then = datetime.fromisoformat(text)
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds() / 3600.0


def source_outage_exit_code(
    hours_since_last_success: float | None,
    stale_alert_hours: float = DEFAULT_STALE_ALERT_HOURS,
) -> int:
    """Exit code for a run that found the CPC source unreachable.

    0 while the last successful ingestion is recent (or unknown, e.g. a
    dry run without database access); 4 once data is older than the alert
    threshold, so a lasting outage still fails the job.
    """
    if (
        hours_since_last_success is not None
        and hours_since_last_success > stale_alert_hours
    ):
        return 4
    return 0


def _navigation_variants(url: str) -> list[str]:
    """Try both canonical CPC hosts when one edge or redirect is unavailable."""
    variants = [url]
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host in {"www.cpc-togo.com", "cpc-togo.com"}:
        alternate = (
            "cpc-togo.com" if host.startswith("www.") else "www.cpc-togo.com"
        )
        # Keep the path and query untouched: only switch the CPC hostname.
        variants.append(urlunsplit(parts._replace(netloc=alternate)))
    return variants


async def _navigate_cpc(
    page: Any,
    url: str,
    timeout_ms: int = 20_000,
    retry_delays_s: tuple[float, ...] = (),
) -> None:
    """Wait for the first document response, not every slow third-party asset.

    CPC is a JavaScript app: its API calls can continue after the document
    starts loading. Waiting for domcontentloaded on a congested server used to
    abort discovery even if the first response had already arrived.

    The CPC server sometimes stops answering for a few minutes (no response at
    all on either host). ``retry_delays_s`` spaces further rounds over both
    hosts instead of lengthening each wait: one entry per extra round.
    """
    errors: list[str] = []
    delays = (None, *retry_delays_s)
    for round_index, delay in enumerate(delays, start=1):
        if delay:
            await asyncio.sleep(delay)
        for candidate in _navigation_variants(url):
            try:
                await page.goto(
                    candidate, wait_until="commit", timeout=timeout_ms
                )
            except Exception as exc:
                errors.append(
                    f"round {round_index}: {candidate}: "
                    f"{type(exc).__name__}: {str(exc)[:160]}"
                )
                continue
            # Best effort only. Extraction and XHR capture continue if loading
            # hangs.
            try:
                await page.wait_for_load_state(
                    "domcontentloaded", timeout=7_000
                )
            except Exception:
                pass
            return
    raise CpcSourceUnavailable(
        f"CPC navigation unavailable ({len(delays)} round(s), both public "
        "hosts tried): " + " | ".join(errors)
    )


# Spaced over about four minutes: CPC outages seen in CI last a few minutes.
INITIAL_NAVIGATION_RETRY_DELAYS_S: tuple[float, ...] = (60.0, 180.0)


async def discover_cpc_source(
    url: str = "https://www.cpc-togo.com/prixproduit",
    browser_ws_endpoint: str | None = None,
    settle_seconds: float = 6.0,
) -> DiscoveryReport:
    """Discover CPC sources using network traffic, scripts and safe UI probes."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is required for discovery. Install requirements-ingestion.txt "
            "and run: playwright install chromium"
        ) from exc

    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    candidates: list[EndpointCandidate] = []
    candidate_keys: set[tuple[str, str]] = set()
    pending: list[asyncio.Task[Any]] = []
    dom_tables: list[dict[str, Any]] = []
    resource_urls: list[str] = []
    visited_pages: list[str] = []
    script_endpoint_hints: list[str] = []
    all_page_text: list[str] = []

    async with async_playwright() as p:
        browser = (
            await p.chromium.connect_over_cdp(browser_ws_endpoint)
            if browser_ws_endpoint
            else await p.chromium.launch(headless=True)
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124 Safari/537.36 AgriTogoData/1.0"
            ),
            locale="fr-FR",
        )
        page = await context.new_page()

        def add_candidate(candidate: EndpointCandidate) -> None:
            key = (candidate.method.upper(), candidate.url)
            if key in candidate_keys:
                for idx, current in enumerate(candidates):
                    if (
                        current.method.upper(),
                        current.url,
                    ) == key and candidate.score > current.score:
                        candidates[idx] = candidate
                        break
                return
            candidate_keys.add(key)
            candidates.append(candidate)

        async def capture(response: Any) -> None:
            request = response.request
            ctype = (await response.all_headers()).get("content-type", "")
            rurl = response.url
            same_family = _same_site(rurl, host)
            interesting = (
                same_family
                or "json" in ctype.lower()
                or "csv" in ctype.lower()
                or any(
                    token in _norm(rurl)
                    for token in (
                        "prix",
                        "price",
                        "market",
                        "marche",
                        "api",
                        "ajax",
                        "data",
                    )
                )
            )
            if not interesting:
                return

            body = ""
            try:
                raw = await response.body()
                if len(raw) <= 3_000_000:
                    body = raw.decode("utf-8", errors="replace")
            except Exception:
                pass

            score, reasons = _score_candidate(rurl, ctype, body)
            if score >= 4:
                post_data = request.post_data
                if post_data and re.search(
                    r"(password|token|secret|authorization)",
                    post_data,
                    re.I,
                ):
                    post_data = None
                add_candidate(
                    EndpointCandidate(
                        url=rurl,
                        method=request.method,
                        content_type=ctype,
                        status=response.status,
                        score=score,
                        request_post_data=post_data,
                        sample=body[:4000],
                        reason=reasons,
                        source_page=page.url,
                        discovered_via="network",
                    )
                )

            if "javascript" in ctype.lower() or rurl.lower().endswith(".js"):
                for hint in _extract_script_endpoint_hints(body, rurl):
                    if not _safe_endpoint_hint(hint, host):
                        continue
                    if hint not in script_endpoint_hints:
                        script_endpoint_hints.append(hint)
                    hint_score = 6 + _market_relevance(hint)
                    if hint_score >= 8:
                        add_candidate(
                            EndpointCandidate(
                                url=hint,
                                method="GET",
                                content_type="application/x-endpoint-hint",
                                status=0,
                                score=hint_score,
                                sample="",
                                reason=["javascript-endpoint-hint"],
                                source_page=page.url,
                                discovered_via="javascript",
                            )
                        )

        def schedule_capture(response: Any) -> None:
            pending.append(asyncio.create_task(capture(response)))

        page.on("response", schedule_capture)

        async def collect_page_snapshot() -> None:
            current_url = page.url
            if current_url not in visited_pages:
                visited_pages.append(current_url)

            try:
                text = (await page.locator("body").inner_text())[:50_000]
            except Exception:
                text = ""
            all_page_text.append(text)

            try:
                resources = await page.evaluate(
                    "() => performance.getEntriesByType('resource').map(x => x.name)"
                )
                resource_urls.extend(resources)
            except Exception:
                pass

            try:
                tables = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('table')).map((table, idx) => {
                        const rows = Array.from(table.querySelectorAll('tr'));
                        const matrix = rows.map(row => Array.from(row.querySelectorAll('th,td'))
                            .map(cell => (cell.innerText || '').trim()));
                        if (!matrix.length) return null;
                        let headers = matrix[0];
                        let data = matrix.slice(1);
                        const thead = Array.from(table.querySelectorAll('thead th'))
                            .map(x => (x.innerText || '').trim());
                        if (thead.length) {
                            headers = thead;
                            const bodyRows = Array.from(table.querySelectorAll('tbody tr'));
                            data = bodyRows.map(row => Array.from(row.querySelectorAll('td'))
                                .map(cell => (cell.innerText || '').trim()));
                        }
                        return {
                            index: idx,
                            page_url: window.location.href,
                            headers,
                            rows: data.slice(0, 1000)
                        };
                    }).filter(Boolean)"""
                )
                dom_tables.extend(tables)
            except Exception:
                pass

            try:
                inline_scripts = await page.locator(
                    "script:not([src])"
                ).all_text_contents()
                for script in inline_scripts:
                    for hint in _extract_script_endpoint_hints(
                        script,
                        current_url,
                    ):
                        if (
                            _safe_endpoint_hint(hint, host)
                            and hint not in script_endpoint_hints
                        ):
                            script_endpoint_hints.append(hint)
                            add_candidate(
                                EndpointCandidate(
                                    url=hint,
                                    method="GET",
                                    content_type=(
                                        "application/x-endpoint-hint"
                                    ),
                                    status=0,
                                    score=7 + _market_relevance(hint),
                                    reason=[
                                        "inline-script-endpoint-hint",
                                    ],
                                    source_page=current_url,
                                    discovered_via="javascript",
                                )
                            )
            except Exception:
                pass

        async def settle() -> None:
            # No networkidle wait: analytics/polling may never go idle.
            await page.wait_for_timeout(int(settle_seconds * 1000))
            if pending:
                tasks = pending[:]
                pending.clear()
                done, waiting = await asyncio.wait(tasks, timeout=8.0)
                for task in waiting:
                    task.cancel()
                if done:
                    await asyncio.gather(*done, return_exceptions=True)
                if waiting:
                    await asyncio.gather(*waiting, return_exceptions=True)

        async def safe_filter_probe() -> None:
            selects = page.locator("select")
            try:
                count = min(await selects.count(), 4)
            except Exception:
                count = 0
            for idx in range(count):
                select = selects.nth(idx)
                try:
                    options = await select.locator("option").evaluate_all(
                        """els => els.map((o, i) => ({
                            index:i, value:o.value, text:(o.innerText||'').trim(),
                            disabled:o.disabled
                        }))"""
                    )
                    usable = [
                        item
                        for item in options
                        if (
                            not item["disabled"]
                            and str(item["value"]).strip()
                            and _norm(item["text"])
                            not in {
                                "choisir",
                                "selectionner",
                                "tous",
                                "tout",
                            }
                        )
                    ]
                    if usable:
                        await select.select_option(
                            value=str(usable[0]["value"])
                        )
                        await page.wait_for_timeout(900)
                except Exception:
                    continue

            safe_pattern = re.compile(
                (
                    r"(afficher|rechercher|chercher|filtrer|actualiser|"
                    r"consulter|voir|charger)"
                ),
                re.I,
            )
            buttons = page.locator(
                "button, input[type=submit], a"
            )
            try:
                count = min(await buttons.count(), 120)
            except Exception:
                count = 0
            clicked = 0
            for idx in range(count):
                if clicked >= 4:
                    break
                node = buttons.nth(idx)
                try:
                    is_input = await node.evaluate(
                        "(el) => el.tagName === 'INPUT'"
                    )
                    text = (
                        await node.get_attribute("value")
                        if is_input
                        else await node.inner_text()
                    ) or ""
                    href = await node.get_attribute("href")
                    if href:
                        continue
                    if safe_pattern.search(text) is None:
                        continue
                    if re.search(
                        (
                            r"(supprimer|delete|envoyer|payer|"
                            r"connexion|login|inscrire)"
                        ),
                        text,
                        re.I,
                    ):
                        continue
                    if not await node.is_visible():
                        continue
                    await node.click(timeout=3000)
                    clicked += 1
                    await page.wait_for_timeout(1200)
                except Exception:
                    continue

        await _navigate_cpc(
            page, url, retry_delays_s=INITIAL_NAVIGATION_RETRY_DELAYS_S
        )
        await settle()
        page_title = await page.title()
        await collect_page_snapshot()

        try:
            links = await page.locator("a[href]").evaluate_all(
                """els => els.map(a => ({
                    href: a.href,
                    text: (a.innerText || a.getAttribute('aria-label') || '').trim()
                }))"""
            )
        except Exception:
            links = []

        relevant_pages: list[tuple[int, str]] = []
        for item in links:
            href = str(item.get("href") or "")
            text = str(item.get("text") or "")
            if not href or not _same_site(href, host):
                continue
            score = _market_relevance(href + " " + text)
            if score >= 3:
                relevant_pages.append((score, href))

        ordered_pages = [url]
        for _, href in sorted(
            relevant_pages,
            reverse=True,
        ):
            if href not in ordered_pages:
                ordered_pages.append(href)
        ordered_pages = ordered_pages[:8]

        for target in ordered_pages:
            if target != page.url:
                try:
                    await _navigate_cpc(page, target, timeout_ms=15_000)
                    await settle()
                except Exception:
                    continue
            await safe_filter_probe()
            await settle()
            await collect_page_snapshot()

        if pending:
            tasks = pending[:]
            pending.clear()
            _, waiting = await asyncio.wait(tasks, timeout=8.0)
            for task in waiting:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        page_url = page.url
        joined_text = "\n".join(all_page_text)
        unit_hint = None
        norm_text = _norm(joined_text)
        if (
            re.search(
                r"(fcfa|fca|cfa).{0,12}(kg|kilogram)",
                joined_text,
                re.I | re.S,
            )
            or "prixkg" in norm_text
        ):
            unit_hint = "kg"

        await context.close()
        await browser.close()

    candidates.sort(
        key=lambda item: item.score,
        reverse=True,
    )
    return DiscoveryReport(
        source_url=url,
        discovered_at=_now_iso(),
        page_title=page_title,
        page_url=page_url,
        candidates=candidates[:50],
        dom_tables=dom_tables[:100],
        resource_urls=list(
            dict.fromkeys(resource_urls)
        )[:1000],
        visited_pages=list(
            dict.fromkeys(visited_pages)
        ),
        script_endpoint_hints=script_endpoint_hints[:200],
        unit_hint=unit_hint,
        currency_hint="FCFA",
    )

MAX_FEED_PAGES = 40


def fetch_remaining_pages(
    url: str,
    first_text: str,
    *,
    headers: dict[str, str],
    timeout: int = 30,
    max_pages: int = MAX_FEED_PAGES,
) -> str:
    """Complète un flux JSON paginé (Spring : `content`, `totalPages`).

    L'API SIM-CPC (`.../getAllValidation?page=0&size=500`) renvoie 500 relevés
    sur 3 482, sans tri. Lire la seule page 0 donnait les plus anciens (janvier)
    et ratait tout le reste. On récupère donc les pages suivantes et on rend un
    JSON unique `{"content": [...]}`. Hors flux paginé, le texte est rendu tel quel.
    """
    try:
        first = json.loads(first_text)
    except (TypeError, ValueError):
        return first_text
    if not isinstance(first, dict) or not isinstance(first.get("content"), list):
        return first_text
    total_pages = first.get("totalPages")
    if not isinstance(total_pages, int) or total_pages <= 1:
        return first_text

    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if "page" not in query:
        return first_text

    try:
        initial_page = int(query["page"])
    except ValueError:
        return first_text
    if initial_page < 0 or initial_page >= total_pages:
        return first_text

    records = list(first["content"])
    fetched_pages = 1
    # Cached endpoints may be page=5 or page=6: always fetch page=0 too,
    # and never fetch the initial page twice.
    for page in range(min(total_pages, max_pages)):
        if page == initial_page:
            continue
        query["page"] = str(page)
        page_url = urlunsplit(parts._replace(query=urlencode(query)))
        response = requests.get(page_url, headers=headers, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        content = payload.get("content") if isinstance(payload, dict) else None
        if not isinstance(content, list):
            break
        records.extend(content)
        fetched_pages += 1
    return json.dumps(
        {
            "content": records,
            "totalElements": first.get("totalElements"),
            "totalPages": total_pages,
            "pagesFetched": fetched_pages,
        },
        ensure_ascii=False,
    )


def fetch_candidate(candidate: dict[str, Any], timeout: int = 30) -> tuple[str, str]:
    """Fetch a discovered public endpoint directly after browser discovery."""
    url = candidate["url"]
    method = (candidate.get("method") or "GET").upper()
    headers = {
        "User-Agent": "AgriTogoData/1.0 (+market intelligence; respectful polling)",
        "Accept": "application/json,text/csv,text/plain,text/html;q=0.8,*/*;q=0.5",
        "Referer": "https://www.cpc-togo.com/prixproduit",
    }
    kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    post_data = candidate.get("request_post_data")
    if method == "POST" and post_data:
        if post_data.lstrip().startswith(("{", "[")):
            try:
                kwargs["json"] = json.loads(post_data)
            except json.JSONDecodeError:
                kwargs["data"] = post_data
        else:
            kwargs["data"] = post_data

    response = requests.request(method, url, **kwargs)
    response.raise_for_status()
    text = response.text
    if method == "GET":
        text = fetch_remaining_pages(url, text, headers=headers, timeout=timeout)
    return text, response.headers.get("content-type", "")



class _TableHTMLParser(HTMLParser):
    """Small dependency-free HTML table extractor for XHR/PHP fragments."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._table: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        del attrs
        tag = tag.lower()
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"td", "th"} and self._cell is not None:
            value = " ".join("".join(self._cell).split())
            if self._row is not None:
                self._row.append(value)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._table is not None and any(self._row):
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None


def _dom_tables_from_html(text: str) -> list[dict[str, Any]]:
    parser = _TableHTMLParser()
    parser.feed(text)
    tables: list[dict[str, Any]] = []

    for matrix in parser.tables:
        if len(matrix) < 2:
            continue
        headers = [cell.strip() for cell in matrix[0]]
        width = len(headers)
        if width < 2:
            continue
        rows = []
        for row in matrix[1:]:
            values = list(row) + [""] * max(0, width - len(row))
            rows.append(values[:width])
        tables.append({"headers": headers, "rows": rows})

    return tables


def _find_record_lists(payload: Any, depth: int = 0) -> list[list[dict[str, Any]]]:
    """Find JSON arrays that look like records without assuming one API schema."""
    if depth > 8:
        return []
    found: list[list[dict[str, Any]]] = []
    if isinstance(payload, list) and payload and all(isinstance(x, dict) for x in payload[:20]):
        found.append(payload)
    if isinstance(payload, dict):
        for value in payload.values():
            found.extend(_find_record_lists(value, depth + 1))
    elif isinstance(payload, list):
        for value in payload[:100]:
            if isinstance(value, (dict, list)):
                found.extend(_find_record_lists(value, depth + 1))
    return found


def _records_from_json(text: str) -> list[dict[str, Any]]:
    payload = json.loads(text)
    lists = _find_record_lists(payload)
    if not lists:
        return []
    # Prefer the largest record list; market feeds are usually tabular.
    return max(lists, key=len)


def _detect_field(record: dict[str, Any], aliases: set[str]) -> str | None:
    norms = {_norm(x) for x in aliases}
    for key in record:
        if _norm(key) in norms:
            return key
    return None


def _wide_product_keys(record: dict[str, Any], excluded: Iterable[str]) -> list[str]:
    excluded_norm = {_norm(x) for x in excluded}
    product_keys: list[str] = []
    for key, value in record.items():
        nk = _norm(key)
        if nk in excluded_norm or nk in {_norm(x) for x in META_HEADERS}:
            continue
        if _money(value) is not None:
            product_keys.append(key)
    return product_keys


def _parse_product_dimension(
    header: str,
    unit_hint: str | None,
) -> tuple[str, str, str | None, bool]:
    """Split a wide-table column into product, sale level and unit.

    CPC historically distinguishes retail (détail) and wholesale (gros)
    prices. Some SIM tables encode that dimension directly in column names.
    """
    raw = " ".join(str(header).split())
    lowered = unicodedata.normalize("NFKD", raw)
    lowered = "".join(
        char
        for char in lowered
        if not unicodedata.combining(char)
    ).lower()

    price_type = "unknown"
    if re.search(r"\b(gros|grossiste|wholesale)\b", lowered):
        price_type = "wholesale"
    elif re.search(r"\b(detail|retail|detaillant)\b", lowered):
        price_type = "retail"

    detected_unit = None
    if re.search(r"\b(kg|kilogrammes?|kilos?)\b", lowered):
        detected_unit = "kg"

    product = re.sub(
        (
            r"(?i)\b(?:prix|price|vente|sale|"
            r"gros|grossiste|wholesale|"
            r"d[ée]tail|retail|d[ée]taillant|"
            r"kg|kilogrammes?|kilos?|fcfa|cfa)\b"
        ),
        " ",
        raw,
    )
    product = re.sub(r"[()\[\]/:_-]+", " ", product)
    product = " ".join(product.split()).strip()

    unit = detected_unit or unit_hint
    unit_inferred = bool(unit_hint and not detected_unit)
    return product or raw, price_type, unit, unit_inferred



def normalize_records(
    records: list[dict[str, Any]],
    source_url: str,
    source: str = "SIM-CPC",
    unit_hint: str | None = None,
) -> list[MarketObservation]:
    """Normalize long or wide records into one observation per product/market/date."""
    observations: list[MarketObservation] = []
    if not records:
        return observations

    sample = records[0]
    market_key = _detect_field(sample, MARKET_WORDS)
    date_key = _detect_field(sample, DATE_WORDS)
    product_key = _detect_field(sample, PRODUCT_WORDS)
    price_key = _detect_field(sample, PRICE_WORDS)
    unit_key = _detect_field(sample, UNIT_WORDS)
    currency_key = _detect_field(sample, CURRENCY_WORDS)
    price_type_key = _detect_field(sample, PRICE_TYPE_WORDS)
    region_key = next((k for k in sample if _norm(k) in {"region"}), None)
    locality_key = next(
        (k for k in sample if _norm(k) in {"localite", "commune", "ville", "village"}),
        None,
    )

    for row in records:
        market = str(row.get(market_key, "") if market_key else "").strip()
        observed = _iso_date(row.get(date_key) if date_key else None)

        # Long form: one product + one price per row.
        if product_key and price_key:
            price = _money(row.get(price_key))
            product = str(row.get(product_key, "")).strip()
            inferred_product, inferred_type, inferred_unit, inferred_flag = (
                _parse_product_dimension(product, unit_hint)
            )
            explicit_type = (
                str(row.get(price_type_key, "")).strip()
                if price_type_key
                else ""
            )
            explicit_unit = (
                str(row.get(unit_key, "")).strip()
                if unit_key
                else ""
            )
            if price is not None:
                observations.append(
                    _build_observation(
                        source=source,
                        source_url=source_url,
                        market=market,
                        product=inferred_product,
                        observed=observed,
                        price=price,
                        unit=explicit_unit or inferred_unit,
                        currency=(
                            str(row.get(currency_key, "")).strip()
                            if currency_key
                            else ""
                        ) or "FCFA",
                        price_type=explicit_type or inferred_type,
                        region=str(row.get(region_key, "")).strip() if region_key else None,
                        locality=str(row.get(locality_key, "")).strip() if locality_key else None,
                        raw=row,
                        unit_inferred=(
                            inferred_flag and not explicit_unit
                        ),
                    )
                )
            continue

        # Wide form: market/date columns + one numeric column per product.
        excluded = [
            key for key in (
                market_key, date_key, unit_key, currency_key, price_type_key,
                region_key, locality_key,
            ) if key
        ]
        for key in _wide_product_keys(row, excluded):
            price = _money(row.get(key))
            if price is None:
                continue
            (
                product_name,
                inferred_type,
                inferred_unit,
                inferred_flag,
            ) = _parse_product_dimension(str(key), unit_hint)
            observations.append(
                _build_observation(
                    source=source,
                    source_url=source_url,
                    market=market,
                    product=product_name,
                    observed=observed,
                    price=price,
                    unit=inferred_unit,
                    currency="FCFA",
                    price_type=inferred_type,
                    region=str(row.get(region_key, "")).strip() if region_key else None,
                    locality=str(row.get(locality_key, "")).strip() if locality_key else None,
                    raw=row,
                    unit_inferred=inferred_flag,
                )
            )

    deduped: dict[str, MarketObservation] = {}
    for obs in observations:
        deduped.setdefault(obs.record_hash, obs)
    return list(deduped.values())


def normalize_dom_tables(
    tables: list[dict[str, Any]],
    source_url: str,
    source: str = "SIM-CPC",
    unit_hint: str | None = None,
) -> list[MarketObservation]:
    observations: list[MarketObservation] = []
    for table in tables:
        headers = [str(x).strip() for x in table.get("headers", [])]
        if not headers:
            continue
        records = []
        for row in table.get("rows", []):
            values = list(row) + [""] * max(0, len(headers) - len(row))
            records.append(dict(zip(headers, values[: len(headers)])))
        observations.extend(normalize_records(records, source_url, source, unit_hint))
    deduped: dict[str, MarketObservation] = {}
    for obs in observations:
        deduped.setdefault(obs.record_hash, obs)
    return list(deduped.values())


def normalize_payload(
    text: str,
    content_type: str,
    source_url: str,
    source: str = "SIM-CPC",
    unit_hint: str | None = None,
) -> list[MarketObservation]:
    """Normalize JSON feeds or HTML/PHP table fragments."""
    lowered = content_type.lower()
    stripped = text.lstrip()

    if "json" in lowered or stripped.startswith(("{", "[")):
        try:
            return normalize_records(
                _records_from_json(text),
                source_url,
                source,
                unit_hint,
            )
        except Exception:
            return []

    if "html" in lowered or "<table" in stripped.lower():
        try:
            tables = _dom_tables_from_html(text)
            return normalize_dom_tables(
                tables,
                source_url,
                source,
                unit_hint,
            )
        except Exception:
            return []

    return []

def _build_observation(
    *,
    source: str,
    source_url: str,
    market: str,
    product: str,
    observed: str | None,
    price: float,
    unit: str | None,
    currency: str,
    price_type: str,
    region: str | None,
    locality: str | None,
    raw: dict[str, Any],
    unit_inferred: bool,
) -> MarketObservation:
    quality = 1.0
    reasons: list[str] = []

    if not market:
        quality -= 0.35
        reasons.append("missing_market")
    if not product:
        quality -= 0.35
        reasons.append("missing_product")
    if not observed:
        quality -= 0.25
        reasons.append("missing_date")
    if price <= 0:
        quality -= 0.60
        reasons.append("invalid_price")
    if not unit:
        unit = "unknown"
        quality -= 0.12
        reasons.append("unknown_unit")
    if unit_inferred:
        quality -= 0.05
        reasons.append("unit_inferred")

    status = "accepted"
    if not market or not product or not observed or price <= 0:
        status = "needs_review" if price > 0 else "rejected"

    return MarketObservation(
        source=source,
        source_url=source_url,
        market_raw=market,
        product_raw=product,
        observed_at=observed or datetime.now(timezone.utc).date().isoformat(),
        price=price,
        unit=unit,
        currency=currency or "FCFA",
        price_type=price_type or "unknown",
        region_raw=region or None,
        locality_raw=locality or None,
        raw_record=raw,
        unit_inferred=unit_inferred,
        quality_score=max(0.0, round(quality, 3)),
        quality_status=status,
        quality_reason=",".join(reasons) or None,
    )


def extract_from_discovery(report: DiscoveryReport) -> tuple[list[MarketObservation], dict[str, Any]]:
    """Use the best discovered source, falling back to rendered DOM tables."""
    attempts: list[dict[str, Any]] = []

    for candidate in report.candidates:
        if candidate.score < 10:
            continue
        try:
            text, ctype = fetch_candidate(asdict(candidate))
            observations = normalize_payload(
                text,
                ctype,
                candidate.url,
                source="SIM-CPC",
                unit_hint=report.unit_hint,
            )
            attempts.append({
                "url": candidate.url,
                "score": candidate.score,
                "observations": len(observations),
                "mode": "direct_endpoint",
            })
            if observations:
                return observations, {
                    "mode": "direct_endpoint",
                    "endpoint": candidate.url,
                    "attempts": attempts,
                    "raw_text": text[:500_000],
                    "content_type": ctype,
                }
        except Exception as exc:
            attempts.append({
                "url": candidate.url,
                "score": candidate.score,
                "observations": 0,
                "mode": "direct_endpoint",
                "error": str(exc)[:300],
            })

    observations = normalize_dom_tables(
        report.dom_tables,
        report.page_url or report.source_url,
        source="SIM-CPC",
        unit_hint=report.unit_hint,
    )
    return observations, {
        "mode": "browser_dom",
        "endpoint": report.page_url or report.source_url,
        "attempts": attempts,
        "raw_text": json.dumps(report.dom_tables, ensure_ascii=False)[:500_000],
        "content_type": "application/json+dom-table",
    }
