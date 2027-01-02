"""Tests E2E Playwright de remédiation frontend paper trading (audit 2026-01-02).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-COV01-N01 | Serveur réel, pool asyncpg/Redis async simulés, login nominal + logout | Équivalence - cycle de vie | Dashboard chargé, logout → login, aucune `pageerror`/5xx imprévue | COV-01 / COV-02 / FE-09 |
| TC-COV01-N02 | Login identifiants invalides puis valides | Équivalence - auth UI | Erreur 401 affichée, mot de passe vidé, puis dashboard | COV-01 / FE-18 |
| TC-COV01-B01 | Viewport mobile 375x667 | Limite - responsive | Sidebar pleine largeur (>300 px), pas de `pageerror` | COV-01 |
| TC-COV01-N03 | Modale Panic : focus initial, Escape | Équivalence - accessibilité | Focus sur Annuler, Escape ferme, focus restitué | COV-01 |
| TC-COV01-N04 | Jeu de données réaliste pool + Redis async | Équivalence - données | KPI, positions, configs, transactions, évaluations, heartbeat chargés sans 5xx | COV-01 |
| TC-COV04-N01 | Sélection actif SAP sur graphique nominal | Équivalence - Lightweight Charts v4 | Canvas rendu, placeholders masqués, KPI calculés, cache Redis alimenté | COV-04 / FE-05 |
| TC-COV04-B01 | `/api/candles` renvoie `[]` | Limite - vide | Placeholder `Stale Market Data`, aucun toast | COV-04 / FE-06 |
| TC-COV04-E01 | `/api/candles` ou `/api/performance/metrics` renvoie 500/503/429 | Erreur - API | Placeholder `Error Loading Data`, un seul toast, aucun `pageerror` | COV-04 / FE-06 |
| TC-COV04-E02 | Vendor Lightweight Charts absent (route abort) | Erreur - dépendance statique | Placeholder `Lightweight Charts Unavailable`, sélecteur désactivé, toast dédié | COV-04 / FE-05 |
| TC-COV04-N02 | Panic nominal + double dispatch clic | Équivalence - liquidation | Un seul POST panic, modale fermée, toast succès, état critique rafraîchi | COV-04 / FE-04 |
| TC-COV04-E03 | Panic 409, 502 partiel, 503 | Erreur - échecs broker/DB | Message `detail` + positions échouées, refresh critique, bouton réactivé, aucun toast | COV-04 / FE-04 |
| TC-COV04-E04 | Panic timeout (AbortError accéléré) | Erreur - timeout 90 s | Message timeout affiché, refresh critique, aucun toast | COV-04 / FE-04 |
| TC-COV04-N03 | Resume 503 puis 200 sur Kill Switch suspendu | Équivalence - reprise | Détail 503 puis reprise 200, modale fermée, toast succès | COV-04 / FE-04 |
| TC-COV04-E05 | Heartbeat + Kill Switch en 503, Retry-After 30 s | Erreur - panne DB | `Engine Offline`, Kill Switch dégradé, un seul cycle heartbeat/KS, aucune tempête | COV-04 / FE-08 |
"""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

import pytest
import uvicorn
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Route,
    sync_playwright,
)

import backtest_engine.live.paper_trading.api as api_module
from backtest_engine.live.paper_trading.api import create_session_token, get_hmac_secret
from run_paper_trader import app

TEST_USER = "admin_test"
TEST_PASSWORD = "password_test"
BASE_TIME = datetime(2027, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
ORIGINAL_LIFESPAN_CONTEXT = app.router.lifespan_context


# ---------------------------------------------------------------------------
# Doubles de test asyncpg / Redis (réversibles via la fixture live_server)
# ---------------------------------------------------------------------------


class _Record(dict):
    """Émule minimal d'un Record asyncpg (accès clé et index entier)."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class _FakeTransaction:
    async def __aenter__(self) -> "_FakeTransaction":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class _FakeAcquire:
    def __init__(self, conn: "_FakeConnection") -> None:
        self._conn = conn

    async def __aenter__(self) -> "_FakeConnection":
        return self._conn

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class _FakeConnection:
    def __init__(self, dataset: dict[str, Any]) -> None:
        self._dataset = dataset

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        normalized = " ".join(sql.split()).lower()
        dataset = self._dataset
        if "from paper_portfolio_balance" in normalized:
            return dataset["portfolio"]
        if "from paper_positions" in normalized:
            return dataset["positions"]
        if "from paper_transactions" in normalized:
            return dataset["transactions_desc"]
        if "from paper_evaluations" in normalized:
            return dataset["evaluations"]
        if "from paper_strategy_configs" in normalized:
            return dataset["configs"]
        if "from live_candles_1m" in normalized:
            return list(reversed(dataset["candles"]))
        if "from live_prices" in normalized:
            if "group by source" in normalized:
                return [
                    _Record(
                        source="trading212",
                        max_updated=datetime.now(timezone.utc) - timedelta(seconds=2),
                    )
                ]
            return [
                _Record(
                    ticker="sap",
                    price=Decimal("112.5"),
                    updated_at=datetime.now(timezone.utc),
                )
            ]
        return []

    async def fetchrow(self, sql: str, *args: Any) -> _Record | None:
        normalized = " ".join(sql.split()).lower()
        dataset = self._dataset
        if "sum(initial_capital)" in normalized:
            return _Record(initial_capital=Decimal("1000"))
        if "sum(pnl)" in normalized:
            return _Record(open_pnl=Decimal("25"))
        if "max(timestamp) from paper_transactions" in normalized:
            return _Record(max=dataset["transactions_desc"][0]["timestamp"])
        if "max(timestamp) from paper_evaluations" in normalized:
            return _Record(max=dataset["evaluations"][0]["timestamp"])
        if "delete from paper_positions" in normalized:
            return _Record(id=1)
        if "from paper_strategy_configs where id" in normalized:
            return _Record(asset="sap", indicator_params={})
        return None

    async def execute(self, sql: str, *args: Any) -> str:
        return "UPDATE 1"


class _FakePool:
    def __init__(self, dataset: dict[str, Any]) -> None:
        self._conn = _FakeConnection(dataset)

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


class _FakeAsyncRedis:
    """Client Redis async minimal (cache, session store et compteurs de débit)."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int] = {}
        self.counters: dict[str, int] = {}
        self.calls: list[tuple[str, str]] = []

    async def exists(self, key: str) -> int:
        self.calls.append(("exists", key))
        return int(key in self.values)

    async def get(self, key: str) -> Any:
        self.calls.append(("get", key))
        return self.values.get(key)

    async def set(
        self,
        key: str,
        value: Any,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool | None:
        self.calls.append(("set", key))
        if nx and key in self.values:
            return None
        self.values[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def setex(self, key: str, ttl: int, value: Any) -> bool:
        self.calls.append(("setex", key))
        self.values[key] = value
        self.ttls[key] = ttl
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            self.calls.append(("delete", key))
            if key in self.values:
                del self.values[key]
                removed += 1
        return removed

    async def incr(self, key: str) -> int:
        self.calls.append(("incr", key))
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = seconds
        return True

    async def ttl(self, key: str) -> int:
        return self.ttls.get(key, 60)


def _build_dataset() -> dict[str, Any]:
    buy_time = BASE_TIME - timedelta(days=1)
    sell_time = BASE_TIME - timedelta(minutes=30)
    candles = [
        {
            "timestamp_minute": BASE_TIME + timedelta(minutes=index),
            "open": Decimal("100") + index,
            "high": Decimal("102") + index,
            "low": Decimal("99") + index,
            "close": Decimal("101") + index,
        }
        for index in range(3)
    ]
    transactions_desc = [
        {
            "id": 2,
            "timestamp": sell_time,
            "asset": "SAP",
            "strategy_name": "momentum",
            "action": "SELL",
            "qty": Decimal("3"),
            "price": Decimal("110"),
            "total_value": Decimal("330"),
            "exit_reason": "TAKE_PROFIT",
        },
        {
            "id": 1,
            "timestamp": buy_time,
            "asset": "SAP",
            "strategy_name": "momentum",
            "action": "BUY",
            "qty": Decimal("5"),
            "price": Decimal("100"),
            "total_value": Decimal("500"),
            "exit_reason": None,
        },
    ]
    return {
        "portfolio": [
            _Record(
                source="trading212",
                paper_cash_balance=Decimal("1500"),
                allocated_balance=Decimal("900"),
                total_nav=Decimal("2400"),
                last_updated=BASE_TIME,
            )
        ],
        "positions": [
            _Record(
                id=1,
                asset="SAP",
                strategy_name="momentum",
                qty=Decimal("2"),
                entry_price=Decimal("100"),
                current_price=Decimal("112.5"),
                pnl=Decimal("25"),
                updated_at=BASE_TIME,
            )
        ],
        "transactions_desc": transactions_desc,
        "evaluations": [
            _Record(
                id=1,
                timestamp=BASE_TIME - timedelta(minutes=5),
                strategy_name="momentum",
                asset="SAP",
                timeframe="M1",
                price=Decimal("112.5"),
                signal_type="ENTRY",
                signal_triggered=False,
                status="NO_SIGNAL",
                fail_reason=None,
                details={"rsi": 42.0},
            )
        ],
        "configs": [
            _Record(
                id=1,
                strategy_name="momentum",
                asset="SAP",
                timeframe="M1",
                kelly_weight=Decimal("0.5"),
                initial_capital=Decimal("1000"),
                initial_capital_bucket=Decimal("300"),
                max_capital_bucket=Decimal("1000"),
                max_entry_price=Decimal("200"),
                is_active=True,
                indicator_params={"rsi_period": 14},
                run_status="active",
                last_error=None,
                warmup_progress=None,
            )
        ],
        "candles": candles,
    }


@dataclass
class _TestServer:
    url: str
    fake_redis: _FakeAsyncRedis
    pool: _FakePool


@dataclass
class _BrowserPage:
    page: Page
    context: BrowserContext
    monitor: "_PageMonitor"
    server: _TestServer


class _PageMonitor:
    def __init__(self, page: Page) -> None:
        self.page_errors: list[str] = []
        self.console_errors: list[str] = []
        self.responses_5xx: list[tuple[int, str]] = []
        self.requests: list[str] = []
        self.allowed_5xx: list[tuple[str, set[int] | None]] = []
        page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        page.on(
            "console",
            lambda message: self.console_errors.append(message.text)
            if message.type == "error"
            else None,
        )
        page.on("response", self._on_response)
        page.on("request", lambda request: self.requests.append(request.url))

    def _on_response(self, response: Any) -> None:
        if response.status >= 500:
            self.responses_5xx.append((response.status, response.url))

    def allow_5xx(
        self,
        url_substring: str,
        statuses: int | tuple[int, ...] | None = None,
    ) -> None:
        if statuses is None:
            status_set = None
        elif isinstance(statuses, int):
            status_set = {statuses}
        else:
            status_set = set(statuses)
        self.allowed_5xx.append((url_substring, status_set))

    def unexpected_5xx(self) -> list[tuple[int, str]]:
        unexpected: list[tuple[int, str]] = []
        for status, url in self.responses_5xx:
            allowed = any(
                substring in url and (statuses is None or status in statuses)
                for substring, statuses in self.allowed_5xx
            )
            if not allowed:
                unexpected.append((status, url))
        return unexpected

    def assert_clean(self) -> None:
        assert self.page_errors == [], (
            f"Uncaught page errors: {self.page_errors}\n"
            f"Console errors: {self.console_errors}"
        )
        unexpected = self.unexpected_5xx()
        assert unexpected == [], (
            f"Unexpected 5xx responses: {unexpected}\n"
            f"Console errors: {self.console_errors}"
        )


class _UvicornServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        pass


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def live_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_TestServer]:
    import backtest_engine.live.connection as connection

    fake_redis = _FakeAsyncRedis()
    pool = _FakePool(_build_dataset())

    async def _get_pool() -> _FakePool:
        return pool

    monkeypatch.setattr(connection, "get_async_pool", _get_pool)
    monkeypatch.setattr(connection, "get_async_redis_client", lambda: fake_redis)
    monkeypatch.setattr(connection, "get_redis_client", lambda: None)
    monkeypatch.setenv("PAPER_TRADER_USER", TEST_USER)
    monkeypatch.setenv("PAPER_TRADER_PASSWORD", TEST_PASSWORD)
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("REDIS_URL_2", "")
    monkeypatch.setenv("ENVIRONMENT", "")
    monkeypatch.setenv("KILL_SWITCH_REQUIRED", "false")
    monkeypatch.delenv("RENDER", raising=False)

    port = _get_free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
    )
    server = _UvicornServer(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 5.0
    while not server.started and time.time() < deadline:
        if not thread.is_alive():
            pytest.fail("Le serveur uvicorn de test s'est arrêté avant le démarrage.")
        time.sleep(0.02)
    assert server.started, "Le serveur uvicorn de test n'a pas démarré dans le délai."

    try:
        yield _TestServer(
            url=f"http://127.0.0.1:{port}",
            fake_redis=fake_redis,
            pool=pool,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        assert app.router.lifespan_context is ORIGINAL_LIFESPAN_CONTEXT


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        try:
            browser_instance = playwright.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover - dépend de l'environnement local
            pytest.skip(
                "Chromium Playwright indisponible. Exécuter: "
                f".venv/bin/playwright install chromium ({exc})"
            )
        yield browser_instance
        browser_instance.close()


@pytest.fixture
def browser_page(
    browser: Browser,
    live_server: _TestServer,
) -> Iterator[_BrowserPage]:
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    monitor = _PageMonitor(page)
    browser_page_info = _BrowserPage(
        page=page,
        context=context,
        monitor=monitor,
        server=live_server,
    )
    try:
        yield browser_page_info
    finally:
        context.close()
        deadline = time.time() + 3.0
        while api_module._sse_active_connections > 0 and time.time() < deadline:
            time.sleep(0.05)


# ---------------------------------------------------------------------------
# Helpers d'interaction
# ---------------------------------------------------------------------------


def _authenticate(context: BrowserContext) -> str:
    token, _ = create_session_token(
        TEST_USER,
        int(time.time()) + 3600,
        get_hmac_secret(),
    )
    context.add_cookies(
        [
            {
                "name": "paper_trader_session",
                "value": token,
                "domain": "127.0.0.1",
                "path": "/",
                "httpOnly": True,
                "sameSite": "Strict",
            }
        ]
    )
    return token


def _wait_dashboard_ready(
    page: Page,
    expected_kill_switch_text: str = "Trading Active",
) -> None:
    page.wait_for_selector("#asset-selector option[value='SAP']", state="attached", timeout=8000)
    page.wait_for_function(
        "() => document.getElementById('positions-body').textContent.includes('SAP')",
        timeout=8000,
    )
    page.wait_for_function(
        "(expected) => document.getElementById('kill-switch-status-text').textContent === expected",
        arg=expected_kill_switch_text,
        timeout=8000,
    )
    page.wait_for_selector("#hb-trading212.fresh", timeout=8000)
    page.wait_for_function(
        "() => document.querySelectorAll('#transactions-body tr').length >= 2",
        timeout=8000,
    )
    page.wait_for_function(
        "() => document.querySelectorAll('#evaluations-body tr').length >= 1",
        timeout=8000,
    )


def _open_dashboard(
    browser_page_info: _BrowserPage,
    expected_kill_switch_text: str = "Trading Active",
) -> None:
    page = browser_page_info.page
    page.goto(browser_page_info.server.url + "/", wait_until="domcontentloaded")
    assert "/login.html" not in page.url
    _wait_dashboard_ready(page, expected_kill_switch_text)


def _request_count(browser_page_info: _BrowserPage, path: str) -> int:
    return sum(
        1
        for url in browser_page_info.monitor.requests
        if urlparse(url).path == path
    )


def _wait_until(page: Page, predicate: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        page.wait_for_timeout(25)
    return predicate()


def _open_panic_modal(page: Page) -> None:
    page.click("#panic-btn")
    page.wait_for_function(
        "() => document.getElementById('panic-modal').style.display === 'flex'"
    )
    page.check("#panic-confirm-1")
    page.check("#panic-confirm-2")
    page.wait_for_function(
        "() => !document.getElementById('execute-panic-btn').disabled"
    )


def _panic_error_locator(page: Page) -> Any:
    return page.locator("#panic-error")


# ---------------------------------------------------------------------------
# COV-01 — Fixture Playwright réversible, pageerrors et 5xx
# ---------------------------------------------------------------------------


def test_cov01_login_flow_logout_and_no_page_errors(browser_page: _BrowserPage) -> None:
    # Given: un navigateur sans session et un backend paper trading aux dépendances simulées
    page = browser_page.page
    server_url = browser_page.server.url

    # When: l'utilisateur ouvre la racine, tente de mauvais identifiants puis se connecte
    page.goto(server_url, wait_until="domcontentloaded")
    page.wait_for_url("**/login.html")
    assert "Login - Paper Trading Dashboard" in page.title()

    page.fill("#username", "wrong_user")
    page.fill("#password", "wrong_pass")
    page.click("#submitBtn")
    page.wait_for_selector("#errorAlert", state="visible")
    error_text = page.locator("#errorAlert").inner_text()
    assert "incorrect" in error_text.lower() or "invalid" in error_text.lower()
    assert page.input_value("#password") == ""

    page.fill("#username", TEST_USER)
    page.fill("#password", TEST_PASSWORD)
    page.click("#submitBtn")
    page.wait_for_url(f"{server_url}/")
    assert "Paper Trading" in page.title()
    _wait_dashboard_ready(page)

    # When: l'utilisateur se déconnecte via le bouton de la sidebar
    page.click("#btn-logout")
    page.wait_for_url("**/login.html")

    # Then: la session est révoquée et une nouvelle visite redirige vers login
    page.goto(f"{server_url}/", wait_until="domcontentloaded")
    page.wait_for_url("**/login.html")

    # Then: aucune erreur JS non capturée ni 5xx inattendue, lifespan non muté
    assert app.router.lifespan_context is ORIGINAL_LIFESPAN_CONTEXT
    browser_page.monitor.assert_clean()


def test_cov01_responsive_sidebar_mobile_no_errors(browser_page: _BrowserPage) -> None:
    # Given: session authentifiée et dashboard chargé
    _authenticate(browser_page.context)
    _open_dashboard(browser_page)

    # When: le viewport passe en mobile étroit
    browser_page.page.set_viewport_size({"width": 375, "height": 667})
    box = browser_page.page.locator(".sidebar").bounding_box()

    # Then: la sidebar reste lisible sur toute la largeur sans erreur JS
    assert box is not None
    assert box["width"] > 300
    browser_page.monitor.assert_clean()


def test_cov01_panic_modal_accessibility_focus_and_escape(
    browser_page: _BrowserPage,
) -> None:
    # Given: dashboard chargé et authentifié
    _authenticate(browser_page.context)
    _open_dashboard(browser_page)
    page = browser_page.page

    # When: la modale Panic est ouverte puis fermée avec Escape
    page.click("#panic-btn")
    page.wait_for_function(
        "() => document.getElementById('panic-modal').style.display === 'flex'"
    )
    page.wait_for_timeout(100)
    assert page.evaluate("document.activeElement.id === 'cancel-panic-btn'")
    page.keyboard.press("Escape")
    page.wait_for_function(
        "() => document.getElementById('panic-modal').style.display === 'none'"
    )

    # Then: le focus revient au bouton déclencheur et aucune erreur n'est émise
    assert page.evaluate("document.activeElement.id === 'panic-btn'")
    browser_page.monitor.assert_clean()


def test_cov01_dashboard_loads_realistic_mocked_pool_and_redis(
    browser_page: _BrowserPage,
) -> None:
    # Given: un pool asyncpg et un Redis async simulés avec des données réalistes
    _authenticate(browser_page.context)

    # When: le dashboard est ouvert
    _open_dashboard(browser_page)
    page = browser_page.page

    # Then: toutes les vues sont alimentées par le backend sans 5xx
    assert "€2,400.00" in page.locator("#kpi-t212-nav").inner_text()
    assert "€1,500.00" in page.locator("#kpi-t212-cash").inner_text()
    assert "€900.00" in page.locator("#kpi-t212-allocated").inner_text()
    assert "SAP" in page.locator("#positions-body").inner_text()
    assert "momentum" in page.locator("#positions-body").inner_text()
    assert page.locator("#configs-body tr").count() == 1
    assert "momentum" in page.locator("#configs-body").inner_text()
    assert page.locator("#asset-selector option[value='SAP']").count() == 1
    assert page.locator("#heartbeat-dot, #hb-trading212").first.get_attribute("class") is not None
    assert "fresh" in (page.locator("#hb-trading212").get_attribute("class") or "")
    assert page.is_disabled("#resume-btn")
    assert any(operation == "incr" for operation, _ in browser_page.server.fake_redis.calls)
    assert app.router.lifespan_context is ORIGINAL_LIFESPAN_CONTEXT
    browser_page.monitor.assert_clean()


# ---------------------------------------------------------------------------
# COV-04 — Graphique (nominal, vide, erreurs API, vendor absent)
# ---------------------------------------------------------------------------


def test_cov04_chart_nominal_v4_render_and_redis_cache(
    browser_page: _BrowserPage,
) -> None:
    # Given: dashboard chargé et cache Redis simulé
    _authenticate(browser_page.context)
    _open_dashboard(browser_page)
    page = browser_page.page

    # When: l'actif SAP est sélectionné
    page.select_option("#asset-selector", "SAP")
    page.wait_for_function(
        "() => document.getElementById('price-chart').style.display === 'block' "
        "&& document.getElementById('chart-placeholder').style.display === 'none'",
        timeout=8000,
    )

    # Then: le graphique Lightweight Charts v4 et les KPI sont rendus
    assert page.locator("#price-chart canvas").count() >= 1
    assert page.locator("#analytic-winrate").inner_text() == "100.00%"
    assert page.locator("#analytic-tradescount").inner_text() == "1"
    assert "€30.00" in page.locator("#analytic-totalprofit").inner_text()
    assert page.evaluate(
        "() => getComputedStyle(document.getElementById('analytics-grid')).display"
    ) == "grid"

    # Then: les réponses ont transité par le cache Redis async simulé
    redis_values = browser_page.server.fake_redis.values
    assert "perf_metrics:sap" in redis_values
    assert "candles:sap:5000" in redis_values
    browser_page.monitor.assert_clean()


def test_cov04_chart_empty_candles_shows_stale_placeholder(
    browser_page: _BrowserPage,
) -> None:
    # Given: /api/candles renvoie une liste vide
    _authenticate(browser_page.context)
    browser_page.page.route(
        "**/api/candles*",
        lambda route: route.fulfill(
            status=200,
            headers={"Content-Type": "application/json"},
            body="[]",
        ),
    )
    _open_dashboard(browser_page)
    page = browser_page.page

    # When: l'actif SAP est sélectionné
    page.select_option("#asset-selector", "SAP")
    page.wait_for_function(
        "() => document.getElementById('chart-placeholder').style.display === 'flex' "
        "&& document.getElementById('chart-placeholder').textContent.includes('Stale Market Data')",
        timeout=8000,
    )

    # Then: le placeholder de données périmées est affiché sans toast additionnel
    assert page.evaluate(
        "() => document.getElementById('price-chart').style.display"
    ) == "none"
    assert page.locator("#toast-container .toast").count() == 0
    browser_page.monitor.assert_clean()


_CHART_ERROR_CASES = [
    pytest.param("/api/candles", 500, "internal server error", id="candles-500"),
    pytest.param("/api/candles", 503, "temporarily unavailable", id="candles-503"),
    pytest.param("/api/candles", 429, "Too many requests", id="candles-429"),
    pytest.param(
        "/api/performance/metrics", 500, "internal server error", id="metrics-500"
    ),
    pytest.param(
        "/api/performance/metrics", 503, "temporarily unavailable", id="metrics-503"
    ),
    pytest.param(
        "/api/performance/metrics", 429, "Too many requests", id="metrics-429"
    ),
]


@pytest.mark.parametrize("endpoint,status,toast_text", _CHART_ERROR_CASES)
def test_cov04_chart_api_errors_show_placeholder_and_single_toast(
    browser_page: _BrowserPage,
    endpoint: str,
    status: int,
    toast_text: str,
) -> None:
    # Given: l'endpoint graphique échoue avec le statut ciblé
    _authenticate(browser_page.context)
    if status >= 500:
        browser_page.monitor.allow_5xx(endpoint, status)

    def _fulfill(route: Route) -> None:
        headers = {"Content-Type": "application/json"}
        if status == 429:
            headers["Retry-After"] = "5"
        route.fulfill(
            status=status,
            headers=headers,
            body=json.dumps({"detail": "simulated failure"}),
        )

    browser_page.page.route(f"**{endpoint}*", _fulfill)
    _open_dashboard(browser_page)
    page = browser_page.page

    # When: l'actif SAP est sélectionné
    page.select_option("#asset-selector", "SAP")
    page.wait_for_function(
        "() => document.getElementById('chart-placeholder').style.display === 'flex' "
        "&& document.getElementById('chart-placeholder').textContent.includes('Error Loading Data')",
        timeout=8000,
    )

    # Then: le placeholder d'erreur est affiché et un seul toast est émis
    assert page.evaluate(
        "() => document.getElementById('price-chart').style.display"
    ) == "none"
    toasts = page.locator("#toast-container .toast")
    assert toasts.count() == 1
    assert toast_text.lower() in toasts.first.inner_text().lower()
    browser_page.monitor.assert_clean()


def test_cov04_chart_vendor_missing_disables_selector(
    browser_page: _BrowserPage,
) -> None:
    # Given: le bundle vendoré Lightweight Charts ne peut pas être chargé
    _authenticate(browser_page.context)
    browser_page.page.route(
        "**/vendor/lightweight-charts.standalone.production.js",
        lambda route: route.abort(),
    )
    _open_dashboard(browser_page)
    page = browser_page.page

    # When: l'utilisateur tente de sélectionner un actif
    page.select_option("#asset-selector", "SAP")
    page.wait_for_function(
        "() => document.getElementById('chart-placeholder').textContent.includes("
        "'Lightweight Charts Unavailable')",
        timeout=8000,
    )

    # Then: le placeholder dédié et un toast explicite sont affichés, le sélecteur est désactivé
    assert page.is_disabled("#asset-selector")
    toasts = page.locator("#toast-container .toast")
    assert toasts.count() == 1
    assert "Chart library failed to load" in toasts.first.inner_text()
    browser_page.monitor.assert_clean()


# ---------------------------------------------------------------------------
# COV-04 — Panic / Resume
# ---------------------------------------------------------------------------


def test_cov04_panic_nominal_single_post_and_critical_refresh(
    browser_page: _BrowserPage,
) -> None:
    # Given: dashboard prêt et endpoint panic intercepté en succès
    _authenticate(browser_page.context)
    panic_requests: list[Any] = []

    def _fulfill_panic(route: Route) -> None:
        panic_requests.append(route.request)
        route.fulfill(
            status=200,
            headers={"Content-Type": "application/json"},
            body=json.dumps({"status": "success", "closed_positions_count": 2}),
        )

    browser_page.page.route("**/api/control/panic", _fulfill_panic)
    _open_dashboard(browser_page)
    page = browser_page.page
    _open_panic_modal(page)

    before = {
        path: _request_count(browser_page, path)
        for path in ("/api/status/kill-switch", "/api/positions", "/api/portfolio")
    }

    # When: le bouton d'exécution reçoit deux clics programmatiques consécutifs
    page.evaluate(
        "() => {"
        "  const btn = document.getElementById('execute-panic-btn');"
        "  btn.dispatchEvent(new MouseEvent('click', { bubbles: true }));"
        "  btn.dispatchEvent(new MouseEvent('click', { bubbles: true }));"
        "}"
    )
    page.wait_for_function(
        "() => document.getElementById('panic-modal').style.display === 'none'",
        timeout=5000,
    )
    page.wait_for_selector("#toast-container .toast", timeout=5000)

    # Then: un seul POST est parti, avec CSRF JSON, et l'état critique est rafraîchi
    assert len(panic_requests) == 1
    headers = panic_requests[0].headers
    assert headers.get("x-csrftoken")
    assert headers.get("x-csrftoken") != "null"
    assert headers.get("content-type", "").startswith("application/json")
    assert panic_requests[0].post_data == "{}"
    assert "Emergency liquidation successful! 2 positions closed." in page.locator(
        "#toast-container .toast"
    ).first.inner_text()
    for path, count in before.items():
        assert _wait_until(
            page,
            lambda path=path, count=count: _request_count(browser_page, path) >= count + 1,
        ), f"Rafraîchissement critique manquant pour {path}"
    browser_page.monitor.assert_clean()


def test_cov04_panic_failures_409_502_503_refresh_and_keep_modal(
    browser_page: _BrowserPage,
) -> None:
    # Given: /api/control/panic renvoie séquentiellement 409, 502 partiel puis 503
    _authenticate(browser_page.context)
    browser_page.monitor.allow_5xx("/api/control/panic", (502, 503))
    responses = [
        (
            409,
            {"detail": "Fresh live price required before panic close for: SAP"},
            ["Fresh live price required"],
        ),
        (
            502,
            {
                "detail": "Panic liquidation incomplete",
                "status": "partial_failure",
                "failed_positions": [
                    {
                        "asset": "SAP",
                        "strategy_name": "momentum",
                        "status": "PENDING",
                        "error": "Broker timeout",
                    }
                ],
            },
            ["Panic liquidation incomplete", "SAP (momentum): Broker timeout"],
        ),
        (
            503,
            {
                "detail": "Unable to synchronize the Kill Switch state. Trading remains suspended."
            },
            ["Unable to synchronize the Kill Switch state"],
        ),
    ]
    panic_requests: list[Any] = []
    state = {"index": 0}

    def _fulfill_sequence(route: Route) -> None:
        panic_requests.append(route.request)
        status, payload, _expected = responses[state["index"]]
        state["index"] += 1
        headers = {"Content-Type": "application/json"}
        if status == 503:
            headers["Retry-After"] = "5"
        route.fulfill(status=status, headers=headers, body=json.dumps(payload))

    browser_page.page.route("**/api/control/panic", _fulfill_sequence)
    _open_dashboard(browser_page)
    page = browser_page.page
    _open_panic_modal(page)

    # When: chaque échec est déclenché successivement
    for _status, _payload, expected_substrings in responses:
        before = {
            path: _request_count(browser_page, path)
            for path in ("/api/status/kill-switch", "/api/positions", "/api/portfolio")
        }
        page.click("#execute-panic-btn")
        for expected in expected_substrings:
            page.wait_for_function(
                "(expected) => document.getElementById('panic-error').textContent.includes(expected)",
                arg=expected,
                timeout=5000,
            )
        page.wait_for_function(
            "() => !document.getElementById('execute-panic-btn').disabled",
            timeout=5000,
        )

        # Then: la modale reste ouverte, le bouton est réactivé et l'état critique est rafraîchi
        assert page.evaluate(
            "() => document.getElementById('panic-modal').style.display"
        ) == "flex"
        assert page.locator("#toast-container .toast").count() == 0
        for path, count in before.items():
            assert _wait_until(
                page,
                lambda path=path, count=count: _request_count(browser_page, path) >= count + 1,
            ), f"Rafraîchissement critique manquant après échec panic pour {path}"

    # Then: un POST par tentative, tous avec CSRF et JSON
    assert len(panic_requests) == 3
    for request in panic_requests:
        assert request.headers.get("x-csrftoken") not in (None, "", "null")
        assert request.headers.get("content-type", "").startswith("application/json")
    browser_page.monitor.assert_clean()


def test_cov04_panic_timeout_abort_error_refreshes_state(
    browser_page: _BrowserPage,
) -> None:
    # Given: le timer de timeout 90 s du panic est accéléré pour le test et la requête reste bloquée
    browser_page.context.add_init_script(
        """
        (() => {
            const originalSetTimeout = window.setTimeout.bind(window);
            window.setTimeout = (handler, timeout, ...args) => {
                const effective = timeout === 90000 ? 60 : timeout;
                return originalSetTimeout(handler, effective, ...args);
            };
        })();
        """
    )
    _authenticate(browser_page.context)
    panic_requests: list[Any] = []

    def _stall_then_abort(route: Route) -> None:
        panic_requests.append(route.request)
        time.sleep(0.35)
        try:
            route.abort()
        except Exception:
            # La requête a déjà été annulée côté navigateur par AbortController.
            pass

    browser_page.page.route("**/api/control/panic", _stall_then_abort)
    _open_dashboard(browser_page)
    page = browser_page.page
    _open_panic_modal(page)
    before = {
        path: _request_count(browser_page, path)
        for path in ("/api/status/kill-switch", "/api/positions", "/api/portfolio")
    }

    # When: la liquidation est lancée et dépasse le timeout
    page.click("#execute-panic-btn")
    page.wait_for_function(
        "() => document.getElementById('panic-error').textContent.includes("
        "'Emergency liquidation request timed out')",
        timeout=5000,
    )
    page.wait_for_function(
        "() => !document.getElementById('execute-panic-btn').disabled",
        timeout=5000,
    )

    # Then: message de timeout, modale ouverte, état critique rafraîchi et aucun toast
    assert len(panic_requests) == 1
    assert panic_requests[0].headers.get("x-csrftoken") not in (None, "", "null")
    assert page.evaluate(
        "() => document.getElementById('panic-modal').style.display"
    ) == "flex"
    assert page.locator("#toast-container .toast").count() == 0
    for path, count in before.items():
        assert _wait_until(
            page,
            lambda path=path, count=count: _request_count(browser_page, path) >= count + 1,
        ), f"Rafraîchissement critique manquant après timeout panic pour {path}"
    browser_page.monitor.assert_clean()


def test_cov04_resume_failure_503_then_success_200(
    browser_page: _BrowserPage,
) -> None:
    # Given: Kill Switch suspendu sain et /api/control/resume renvoie 503 puis 200
    _authenticate(browser_page.context)
    suspend_payload = {
        "status": "suspended",
        "healthy": True,
        "reason": "Dashboard panic liquidation",
        "source": "local",
        "distributed": False,
    }
    browser_page.page.route(
        "**/api/status/kill-switch",
        lambda route: route.fulfill(
            status=200,
            headers={"Content-Type": "application/json"},
            body=json.dumps(suspend_payload),
        ),
    )
    browser_page.monitor.allow_5xx("/api/control/resume", 503)
    resume_responses = [
        (
            503,
            {"detail": "Unable to synchronize the Kill Switch state. Trading remains suspended."},
        ),
        (200, {"status": "success", "message": "Trading resumed"}),
    ]
    resume_requests: list[Any] = []
    state = {"index": 0}

    def _fulfill_resume(route: Route) -> None:
        resume_requests.append(route.request)
        status, payload = resume_responses[state["index"]]
        state["index"] += 1
        route.fulfill(
            status=status,
            headers={"Content-Type": "application/json"},
            body=json.dumps(payload),
        )

    browser_page.page.route("**/api/control/resume", _fulfill_resume)
    _open_dashboard(browser_page, expected_kill_switch_text="Trading Suspended")
    page = browser_page.page
    page.wait_for_function(
        "() => !document.getElementById('resume-btn').disabled",
        timeout=5000,
    )
    assert "Trading Suspended" in page.locator("#kill-switch-status-text").inner_text()

    # When: la reprise échoue en 503 une première fois
    page.click("#resume-btn")
    page.wait_for_function(
        "() => document.getElementById('resume-modal').style.display === 'flex'"
    )
    page.check("#resume-confirm")
    before_ks = _request_count(browser_page, "/api/status/kill-switch")
    page.click("#execute-resume-btn")
    page.wait_for_function(
        "() => document.getElementById('resume-error').textContent.includes("
        "'Unable to synchronize the Kill Switch state')",
        timeout=5000,
    )
    page.wait_for_function(
        "() => !document.getElementById('execute-resume-btn').disabled",
        timeout=5000,
    )

    # Then: la modale reste ouverte, le détail serveur s'affiche et le Kill Switch est relu
    assert page.evaluate(
        "() => document.getElementById('resume-modal').style.display"
    ) == "flex"
    assert page.locator("#toast-container .toast").count() == 0
    assert _wait_until(
        page,
        lambda: _request_count(browser_page, "/api/status/kill-switch") >= before_ks + 1,
    )

    # When: la seconde tentative réussit en 200
    before_ks_success = _request_count(browser_page, "/api/status/kill-switch")
    page.click("#execute-resume-btn")
    page.wait_for_function(
        "() => document.getElementById('resume-modal').style.display === 'none'",
        timeout=5000,
    )
    page.wait_for_selector("#toast-container .toast", timeout=5000)

    # Then: la modale se ferme, un toast succès apparaît et le Kill Switch est resynchronisé
    assert "Trading resumed after Kill Switch reconciliation." in page.locator(
        "#toast-container .toast"
    ).first.inner_text()
    assert len(resume_requests) == 2
    for request in resume_requests:
        assert request.headers.get("x-csrftoken") not in (None, "", "null")
        assert request.headers.get("content-type", "").startswith("application/json")
    assert _wait_until(
        page,
        lambda: _request_count(browser_page, "/api/status/kill-switch") >= before_ks_success + 1,
    )
    browser_page.monitor.assert_clean()


# ---------------------------------------------------------------------------
# COV-04 — Modes dégradés heartbeat / DB sans tempête de requêtes
# ---------------------------------------------------------------------------


def test_cov04_heartbeat_and_kill_switch_outage_no_request_storm(
    browser_page: _BrowserPage,
) -> None:
    # Given: heartbeat et Kill Switch répondent 503 avec Retry-After 30 s
    _authenticate(browser_page.context)
    browser_page.monitor.allow_5xx("/api/status/heartbeat", 503)
    browser_page.monitor.allow_5xx("/api/status/kill-switch", 503)

    def _fail_heartbeat(route: Route) -> None:
        route.fulfill(
            status=503,
            headers={"Content-Type": "application/json", "Retry-After": "30"},
            body=json.dumps({"detail": "Database temporarily unavailable. Please retry."}),
        )

    def _fail_kill_switch(route: Route) -> None:
        route.fulfill(
            status=503,
            headers={"Content-Type": "application/json"},
            body=json.dumps({"detail": "Kill Switch state unavailable"}),
        )

    browser_page.page.route("**/api/status/heartbeat", _fail_heartbeat)
    browser_page.page.route("**/api/status/kill-switch", _fail_kill_switch)
    page = browser_page.page
    page.goto(browser_page.server.url + "/", wait_until="domcontentloaded")
    page.wait_for_selector("#asset-selector option[value='SAP']", state="attached", timeout=8000)
    page.wait_for_function(
        "() => document.getElementById('kill-switch-status-text').textContent.includes("
        "'Status unavailable')",
        timeout=8000,
    )

    # Then: l'UI passe en mode dégradé sans pageerror
    assert "Engine Offline" in page.locator(".system-status").inner_text()
    assert "offline" in (page.locator("#hb-trading212").get_attribute("class") or "")
    assert page.is_disabled("#resume-btn")
    assert page.locator("#toast-container .toast").count() == 0

    # When: un cycle de polling est déclenché immédiatement (visibilité)
    request_mark = len(browser_page.monitor.requests)
    page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    assert _wait_until(
        page,
        lambda: _request_count(browser_page, "/api/status/kill-switch") >= 2,
        timeout=3.0,
    )
    page.wait_for_timeout(1200)

    # Then: seuls heartbeat et Kill Switch sont appelés, une fois, sans cascade ni rafale
    cycle_paths = [
        urlparse(url).path
        for url in browser_page.monitor.requests[request_mark:]
        if urlparse(url).path.startswith("/api/")
    ]
    assert cycle_paths == ["/api/status/heartbeat", "/api/status/kill-switch"]

    for inactive_path in (
        "/api/portfolio",
        "/api/portfolio/performance",
        "/api/positions",
        "/api/configs",
        "/api/transactions",
        "/api/evaluations",
        "/api/candles",
        "/api/performance/metrics",
    ):
        assert _request_count(browser_page, inactive_path) <= 1, (
            f"Requête en cascade inattendue vers {inactive_path}"
        )
    browser_page.monitor.assert_clean()
