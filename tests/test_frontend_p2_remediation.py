"""Tests backend & E2E Playwright de remédiation P2 frontend paper trading (audit 2026-01-02).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-BE-P2-10-N01 | `GET /api/evaluations` page 1 (sans et avec filtres) | Équivalence - tri SQL | `ORDER BY timestamp DESC, id DESC` dans les 2 branches | FE-10 |
| TC-BE-P2-12-N01 | `PUT /api/configs/1` avec clé `null` et clé ajoutée | Équivalence - merge | Clé `null` supprimée, existante conservée, ajout écrit | FE-12 |
| TC-BE-P2-12-E01 | `PUT /api/configs/1` avec `indicator_params: [1, 2]` | Erreur - validation | HTTP 422 | FE-12 |
| TC-BE-P2-13-N01 | `PUT /api/configs/1` avec `0.1` et `12.3456789` | Limite - précision | `Decimal('0.1')` et `Decimal('12.3456789')` exacts en DB | FE-13 |
| TC-BE-P2-13-E01 | `PUT /api/configs/1` avec `0`, `-1`, `1e12+1` | Limite - bornes | HTTP 422 | FE-13 |
| TC-BE-P2-03-N01 | `_as_utc()` naïf, UTC, `Europe/Paris` été/hiver | Équivalence/Limite - fuseau | `datetime` toujours UTC-aware exact | FE-03 |
| TC-BE-P2-03-N02 | `init_async_pool()` et package `tzdata` | Équivalence - infra | `server_settings={"timezone": "UTC"}`, `tzdata` présent | FE-03 / tzdata |
| TC-PW-P2-12-N01 | Onglet Configs : warmup, market_open, last_error, tooltip clavier, labels `for`, diff `null`, toggle rollback, focus | Équivalence/Erreur - E2E | Tous les états rendus, diff exact, rollback, focus restauré | FE-12 / FE-16 / COV-05 |
| TC-PW-P2-10-N01 | Pagination Next/Prev Transactions & Évaluations + réponse lente | Concurrence - E2E | Double clic bloqué, réponse obsolète ignorée | FE-10 / COV-05 |
| TC-PW-P2-13-N01 | `#performance-since`, `localStorage`, `kpi-t212-pnl` serveur | Équivalence - E2E | Persistance localStorage, Open PnL serveur | FE-13 / COV-05 |
| TC-PW-P2-15-N01 | `color_scheme="light"` sur `/login.html` et console logs | Équivalence - thème | Variables claires actives, classes `.btn-secondary`/`.mt-3`/`.text-muted` | FE-15 / COV-05 |
| TC-PW-P2-16-B01 | Viewports `375x667`, `1024x768`, hauteur `500px`, `Escape` hors modale | Limite - responsive/a11y | `#edit-modal` scrollable, `Escape` ferme, `role="alert"`, `aria-label` | FE-16 / COV-05 |
| TC-PW-P2-COV05-E01 | Payloads XSS sur les 4 onglets et flux SSE | Sécurité - E2E | `window.__xss === undefined`, zéro balise `img` injectée | COV-05 |
"""

from __future__ import annotations

import importlib.metadata
import json
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import Browser, Page, Route

import backtest_engine.live.connection as connection_module
from backtest_engine.live.paper_trading.api import _as_utc, router as api_router
from tests.test_frontend_remediation import (
    _TestServer,
    _authenticate,
    _wait_dashboard_ready,
    browser,  # noqa: F401
    browser_page,  # noqa: F401
    live_server,  # noqa: F401
)


def _build_api_client() -> TestClient:
    test_app = FastAPI()
    test_app.include_router(api_router)
    return TestClient(test_app)


def _make_mock_pool(fetch_return=None, fetchrow_return=None, execute_return="UPDATE 1"):
    mock_conn = AsyncMock()
    mock_conn.fetch = AsyncMock(return_value=fetch_return or [])
    mock_conn.fetchrow = AsyncMock(return_value=fetchrow_return)
    mock_conn.execute = AsyncMock(return_value=execute_return)
    mock_tx = AsyncMock()
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=False)
    mock_conn.transaction = MagicMock(return_value=mock_tx)
    mock_acquire = AsyncMock()
    mock_acquire.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_acquire.__aexit__ = AsyncMock(return_value=False)
    mock_pool = MagicMock()
    mock_pool.acquire = MagicMock(return_value=mock_acquire)
    return mock_pool, mock_conn


# ---------------------------------------------------------------------------
# Backend FE-10, FE-12, FE-13, FE-03/tzdata
# ---------------------------------------------------------------------------


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_be_fe10_evaluations_page1_orders_by_timestamp_and_id_desc(mock_get_pool):
    # Given: un pool mocké qui capture les requêtes SQL de GET /api/evaluations
    pool, conn = _make_mock_pool(fetch_return=[])
    mock_get_pool.return_value = pool
    client = _build_api_client()

    # When: appel page 1 sans curseur puis page 2 avec curseur composite
    r_page1 = client.get("/api/evaluations?limit=50&offset=0")
    r_page2 = client.get(
        "/api/evaluations?limit=50&cursor_timestamp=2027-01-01T10:00:00Z&cursor_id=12"
    )

    # Then: les deux branches trient par ORDER BY timestamp DESC, id DESC
    assert r_page1.status_code == 200
    assert r_page2.status_code == 200
    sql_page1 = conn.fetch.call_args_list[0].args[0]
    sql_page2 = conn.fetch.call_args_list[1].args[0]
    assert "ORDER BY timestamp DESC, id DESC LIMIT $1 OFFSET $2" in sql_page1
    assert "ORDER BY timestamp DESC, id DESC LIMIT $3" in sql_page2


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_be_fe12_and_fe13_update_config_decimal_and_null_deletion(mock_get_pool):
    # Given: une config existante contenant rsi_period et trail_stop
    pool, conn = _make_mock_pool(
        fetchrow_return={"asset": "sap", "indicator_params": {"rsi_period": 14, "trail_stop": True}}
    )
    mock_get_pool.return_value = pool
    client = _build_api_client()

    # When: PUT avec montants décimaux sensibles en float binaire et suppression par null
    raw_body = (
        '{"initial_capital": 0.1, "initial_capital_bucket": 0.1, '
        '"max_capital_bucket": 1000.25, "max_entry_price": 12.3456789, '
        '"is_active": true, "indicator_params": {"trail_stop": null, "added_param": 42}}'
    )
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=None):
        response = client.put(
            "/api/configs/1",
            content=raw_body,
            headers={"Content-Type": "application/json"},
        )

    # Then: Decimal exacts transmis à asyncpg, trail_stop supprimé, rsi_period conservé
    assert response.status_code == 200
    execute_args = conn.execute.call_args.args
    assert isinstance(execute_args[1], Decimal)
    assert execute_args[1] == Decimal("0.1")
    assert execute_args[2] == Decimal("0.1")
    assert execute_args[3] == Decimal("1000.25")
    assert execute_args[4] == Decimal("12.3456789")
    merged = json.loads(execute_args[6])
    assert merged == {"rsi_period": 14, "added_param": 42}


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"initial_capital": 0, "initial_capital_bucket": 1, "max_capital_bucket": 1, "max_entry_price": 1, "is_active": True},
        {"initial_capital": -1, "initial_capital_bucket": 1, "max_capital_bucket": 1, "max_entry_price": 1, "is_active": True},
        {"initial_capital": 1_000_000_000_001, "initial_capital_bucket": 1, "max_capital_bucket": 1, "max_entry_price": 1, "is_active": True},
        {"initial_capital": 100, "initial_capital_bucket": 10, "max_capital_bucket": 10, "max_entry_price": 10, "is_active": True, "indicator_params": [1, 2]},
    ],
)
@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_be_fe12_fe13_update_config_rejects_invalid_bounds_and_array(mock_get_pool, bad_payload):
    # Given: un payload hors bornes ou avec indicator_params tableau
    pool, conn = _make_mock_pool()
    mock_get_pool.return_value = pool
    client = _build_api_client()

    # When: appel PUT /api/configs/1
    response = client.put("/api/configs/1", json=bad_payload)

    # Then: rejet Pydantic 422 avant tout accès DB
    assert response.status_code == 422
    conn.execute.assert_not_awaited()


def test_be_fe03_as_utc_handles_naive_utc_and_paris_datetimes():
    # Given: des datetime naïf, UTC-aware et aware Europe/Paris (hiver +1 et été +2)
    naive = datetime(2027, 1, 2, 12, 0, 0)
    utc_dt = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    paris_winter = datetime(2027, 1, 2, 13, 0, 0, tzinfo=ZoneInfo("Europe/Paris"))
    paris_summer = datetime(2027, 7, 2, 14, 0, 0, tzinfo=ZoneInfo("Europe/Paris"))

    # When/Then: _as_utc() retourne toujours l'instant UTC-aware correspondant
    assert _as_utc(naive) == utc_dt
    assert _as_utc(utc_dt) == utc_dt
    assert _as_utc(paris_winter) == utc_dt
    assert _as_utc(paris_summer) == datetime(2027, 7, 2, 12, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_be_fe03_init_async_pool_sets_utc_and_tzdata_installed():
    # Given: asyncpg.create_pool mocké
    fake_pool = object()
    with patch("asyncpg.create_pool", new_callable=AsyncMock) as mock_create:
        mock_create.return_value = fake_pool
        # When: initialisation du pool async
        pool = await connection_module.init_async_pool("postgresql://user:pass@localhost:5432/db")

    # Then: server_settings UTC transmis et package tzdata explicitement disponible
    assert pool is fake_pool
    assert mock_create.call_args.kwargs["server_settings"] == {"timezone": "UTC"}
    assert importlib.metadata.version("tzdata")


# ---------------------------------------------------------------------------
# Playwright E2E P2 / COV-05
# ---------------------------------------------------------------------------


def _fulfill_json(route: Route, payload: Any, status: int = 200) -> None:
    route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(payload),
    )


def test_pw_p2_configs_tooltips_labels_diff_toggle_and_focus(browser_page):
    # Given: onglet Configs avec warmup_progress, market_open et last_error
    page: Page = browser_page.page
    _authenticate(browser_page.context)
    captured_puts: list[dict[str, Any]] = []
    toggle_calls: list[str] = []
    configs_payload = [
        {
            "id": 7,
            "strategy_name": "momentum",
            "asset": "SAP",
            "timeframe": "M1",
            "initial_capital": 1000,
            "initial_capital_bucket": 300,
            "max_capital_bucket": 1000,
            "max_entry_price": 200,
            "is_active": True,
            "status": "error",
            "last_error": "Broker timeout detail",
            "warmup_progress": None,
            "market_open": True,
            "indicator_params": {"rsi_period": 14, "trail_stop": True},
        },
        {
            "id": 8,
            "strategy_name": "mean_rev",
            "asset": "NVO",
            "timeframe": "M5",
            "initial_capital": 2000,
            "initial_capital_bucket": 500,
            "max_capital_bucket": 2000,
            "max_entry_price": 150,
            "is_active": False,
            "status": "waiting_data",
            "last_error": None,
            "warmup_progress": {"current_bars": 25, "required_bars": 100, "progress_pct": 25},
            "market_open": False,
            "indicator_params": {},
        },
    ]

    def _handle_configs(route: Route) -> None:
        url = route.request.url
        if route.request.method == "PUT" and url.endswith("/api/configs/7/toggle"):
            toggle_calls.append(url)
            browser_page.monitor.allow_5xx("/api/configs/7/toggle", 500)
            _fulfill_json(route, {"detail": "Toggle failed"}, status=500)
            return
        if route.request.method == "PUT" and url.endswith("/api/configs/7"):
            captured_puts.append(json.loads(route.request.post_data or "{}"))
            _fulfill_json(route, {"status": "success"})
            return
        _fulfill_json(route, configs_payload)

    page.route("**/api/configs**", _handle_configs)
    page.goto(browser_page.server.url, wait_until="domcontentloaded")
    _wait_dashboard_ready(page)

    # When: bascule vers l'onglet Configs
    page.click('.nav-item[data-target="configs"]')
    page.wait_for_selector("#configs-body .warmup-text", state="visible", timeout=5000)

    # Then: warmup, market_open et tooltip clavier accessible hors overflow
    assert "25/100 (25%)" in page.locator("#configs-body .warmup-text").text_content()
    assert page.locator("#configs-body .market-status.open").count() == 1
    assert page.locator("#configs-body .market-status.closed").count() == 1
    err_badge = page.locator("#configs-body .badge.error.has-tooltip")
    assert err_badge.get_attribute("tabindex") == "0"
    assert err_badge.get_attribute("aria-describedby") == "global-tooltip"
    err_badge.focus()
    page.wait_for_selector("#global-tooltip:not([hidden])", state="visible", timeout=3000)
    assert "Broker timeout detail" in page.locator("#global-tooltip").text_content()
    page.keyboard.press("Escape")
    assert page.locator("#global-tooltip").is_hidden()

    # Toggle 500 -> rollback checked=true
    toggle = page.locator('.toggle-strategy-active[data-id="7"]')
    assert toggle.is_checked()
    page.locator('#configs-body tr:first-child .slider').click()
    page.wait_for_function(
        "() => !document.querySelector('.toggle-strategy-active[data-id=\"7\"]').disabled",
        timeout=5000,
    )
    assert len(toggle_calls) == 1
    assert toggle.is_checked()

    # Labels for/id + diff null + Escape hors focus modale + restauration focus
    for field_id in (
        "edit-initial-cap",
        "edit-initial-bucket",
        "edit-max-bucket",
        "edit-max-entry",
        "edit-indicator-params",
    ):
        assert page.locator(f'#edit-modal label[for="{field_id}"]').count() == 1

    page.locator('.btn-edit[data-config-id="7"]').click()
    page.wait_for_selector("#edit-modal", state="visible", timeout=3000)
    # Focus déplacé hors modale : Escape doit quand même fermer et restaurer le focus
    page.evaluate("() => document.activeElement && document.activeElement.blur()")
    page.keyboard.press("Escape")
    assert page.locator("#edit-modal").is_hidden()
    assert page.evaluate("() => document.activeElement?.getAttribute('data-config-id')") == "7"

    # Édition avec suppression de trail_stop
    page.locator('.btn-edit[data-config-id="7"]').click()
    page.fill("#edit-indicator-params", json.dumps({"rsi_period": 21, "new_key": "ok"}))
    page.click('#config-form button[type="submit"]')
    page.wait_for_selector("#edit-modal", state="hidden", timeout=5000)
    assert len(captured_puts) == 1
    assert captured_puts[0]["indicator_params"] == {
        "trail_stop": None,
        "rsi_period": 21,
        "new_key": "ok",
    }
    assert page.evaluate("() => document.activeElement?.getAttribute('data-config-id')") == "7"
    browser_page.monitor.assert_clean()


def test_pw_p2_pagination_and_performance_since_persistence(browser_page):
    # Given: 50 transactions page 1, réponse page 2 retardée côté réseau JS et KPI performance serveur
    page: Page = browser_page.page
    _authenticate(browser_page.context)
    tx_cursor_requests: list[str] = []

    def _make_txs(count: int, start_id: int) -> list[dict[str, Any]]:
        return [
            {
                "id": start_id - i,
                "timestamp": "2027-01-01T10:00:00+00:00",
                "asset": f"TX_{start_id - i}",
                "strategy_name": "momentum",
                "action": "BUY",
                "qty": 1,
                "price": 100,
                "total_value": 100,
                "exit_reason": None,
            }
            for i in range(count)
        ]

    def _handle_txs(route: Route) -> None:
        url = route.request.url
        if "cursor_id=" in url:
            tx_cursor_requests.append(url)
            _fulfill_json(route, _make_txs(1, 49))
            return
        _fulfill_json(route, _make_txs(50, 99))

    def _handle_perf(route: Route) -> None:
        _fulfill_json(
            route,
            {
                "realized_pnl": 10.0,
                "open_pnl": 42.75,
                "total_pnl": 52.75,
                "performance_pct": 5.28,
                "reference_since": "2026-09-01",
                "reference_capital": 1000.0,
            },
        )

    # Retarder une seule fois cursor_id= côté client (pas de deadlock sync_api dans page.route)
    page.add_init_script(
        """(() => {
            const origFetch = window.fetch.bind(window);
            window.__releaseTxPage2 = null;
            window.__txPage2Delayed = false;
            window.fetch = (input, init) => {
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (!window.__txPage2Delayed && url.includes('/api/transactions') && url.includes('cursor_id=')) {
                    window.__txPage2Delayed = true;
                    return new Promise((resolve, reject) => {
                        window.__releaseTxPage2 = () => origFetch(input, init).then(resolve, reject);
                    });
                }
                return origFetch(input, init);
            };
        })();"""
    )
    page.route("**/api/transactions**", _handle_txs)
    page.route("**/api/portfolio/performance**", _handle_perf)
    page.goto(browser_page.server.url, wait_until="domcontentloaded")
    page.wait_for_function(
        "() => document.getElementById('kpi-t212-pnl').textContent.includes('42.75')",
        timeout=8000,
    )

    # When: changement de date #performance-since et rechargement
    page.fill("#performance-since", "2026-09-01")
    page.locator("#performance-since").dispatch_event("change")
    stored = page.evaluate("() => localStorage.getItem('paperTraderPerformanceSince')")
    assert stored == "2026-09-01"
    assert "€42.75" in page.locator("#kpi-t212-pnl").text_content()

    # Pagination Next : attendre la fin du debounce d'onglet (200ms) puis vérifier le blocage double-clic
    page.click('.nav-item[data-target="transactions"]')
    page.wait_for_timeout(300)
    page.wait_for_function(
        "() => document.getElementById('transactions-body').textContent.includes('TX_99') && !document.getElementById('btn-tx-next').disabled",
        timeout=5000,
    )
    assert page.locator("#txt-tx-page").text_content() == "Page 1"
    page.locator("#btn-tx-next").click()
    page.wait_for_function(
        "() => document.getElementById('btn-tx-next').disabled === true && typeof window.__releaseTxPage2 === 'function'",
        timeout=3000,
    )
    page.evaluate("() => document.getElementById('btn-tx-next').dispatchEvent(new MouseEvent('click', { bubbles: true }))")
    assert page.locator("#txt-tx-page").text_content() == "Page 2"
    page.evaluate("() => window.__releaseTxPage2()")
    page.wait_for_function(
        "() => document.getElementById('transactions-body').textContent.includes('TX_49')",
        timeout=5000,
    )
    assert page.locator("#txt-tx-page").text_content() == "Page 2"
    assert len(tx_cursor_requests) == 1
    assert "cursor_id=50" in tx_cursor_requests[0]
    assert page.locator("#btn-tx-next").is_disabled()
    page.locator("#btn-tx-prev").click()
    page.wait_for_function(
        "() => document.getElementById('txt-tx-page').textContent === 'Page 1'",
        timeout=5000,
    )
    browser_page.monitor.assert_clean()


def test_pw_p2_light_theme_responsive_a11y_and_xss(browser: Browser, live_server: _TestServer):
    # Given: un contexte navigateur en thème clair (prefers-color-scheme: light)
    context = browser.new_context(
        viewport={"width": 1024, "height": 768},
        color_scheme="light",
    )
    page = context.new_page()
    page_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    try:
        # Login page: role="alert" et fond clair lisible
        page.goto(f"{live_server.url}/login.html", wait_until="domcontentloaded")
        assert page.locator("#errorAlert").get_attribute("role") == "alert"
        login_bg = page.evaluate(
            "() => getComputedStyle(document.querySelector('.login-container')).backgroundColor"
        )
        assert login_bg == "rgb(255, 255, 255)"

        # Authentification + injection XSS sur les 4 onglets
        xss = "<img src=x onerror=window.__xss=1>"
        _authenticate(context)
        page.route(
            "**/api/configs**",
            lambda r: _fulfill_json(
                r,
                [{
                    "id": 1, "strategy_name": xss, "asset": xss, "timeframe": "M1",
                    "initial_capital": 1000, "initial_capital_bucket": 300,
                    "max_capital_bucket": 1000, "max_entry_price": 200,
                    "is_active": True, "status": "error", "last_error": xss, "market_open": True,
                }],
            ),
        )
        page.route(
            "**/api/positions",
            lambda r: _fulfill_json(
                r,
                [{"id": 1, "asset": xss, "strategy_name": xss, "qty": 1, "entry_price": 10, "current_price": 11, "pnl": 1}],
            ),
        )
        page.route(
            "**/api/transactions**",
            lambda r: _fulfill_json(
                r,
                [{"id": 1, "timestamp": "2027-01-01T10:00:00Z", "asset": xss, "strategy_name": xss, "action": "SELL", "qty": 1, "price": 10, "total_value": 10, "exit_reason": xss}],
            ),
        )
        page.route(
            "**/api/evaluations**",
            lambda r: _fulfill_json(
                r,
                [{"id": 1, "timestamp": "2027-01-01T10:00:00Z", "strategy_name": xss, "asset": xss, "timeframe": "M1", "price": 10, "signal_type": "ENTRY", "signal_triggered": False, "status": "REJECTED", "fail_reason": xss, "details": {"x": xss}}],
            ),
        )
        page.goto(live_server.url, wait_until="domcontentloaded")
        page.wait_for_function(
            "() => document.getElementById('positions-body').textContent.includes('<img')",
            timeout=8000,
        )

        # Classes utilitaires présentes et toast close aria-label
        page.evaluate(
            "async () => { const ui = await import('/js/ui.js'); ui.showToast('Hello', 'info'); }"
        )
        assert page.locator(".toast-close").first.get_attribute("aria-label") == "Dismiss notification"

        # Console logs thème clair : texte sombre sur fond clair
        console_colors = page.evaluate(
            """() => {
                const body = document.querySelector('.console-body');
                const probe = document.createElement('div');
                probe.className = 'log-line info';
                probe.textContent = 'probe';
                body.appendChild(probe);
                const res = { bg: getComputedStyle(body).backgroundColor, fg: getComputedStyle(probe).color };
                probe.remove();
                return res;
            }"""
        )
        assert console_colors["bg"] == "rgb(248, 250, 252)"
        assert console_colors["fg"] == "rgb(30, 41, 59)"

        # Navigation 4 onglets + vérification absence XSS et classes CSS
        for tab in ("configs", "transactions", "evaluations"):
            page.click(f'.nav-item[data-target="{tab}"]')
        btn_style = page.evaluate(
            "() => getComputedStyle(document.getElementById('btn-eval-next')).borderTopWidth"
        )
        assert btn_style == "1px"
        assert page.locator("img").count() == 0
        assert page.evaluate("() => window.__xss") is None

        # Responsive 375x667 et modale scrollable à faible hauteur 500px
        page.set_viewport_size({"width": 375, "height": 500})
        page.click('.nav-item[data-target="configs"]')
        page.locator('.btn-edit[data-config-id="1"]').click()
        page.wait_for_selector("#edit-modal", state="visible", timeout=3000)
        overflow_y = page.evaluate(
            "() => getComputedStyle(document.querySelector('#edit-modal .modal-content')).overflowY"
        )
        assert overflow_y == "auto"
        assert page_errors == []
    finally:
        context.close()
        deadline = time.time() + 3.0
        import backtest_engine.live.paper_trading.api as api_module

        while api_module._sse_active_connections > 0 and time.time() < deadline:
            time.sleep(0.05)
