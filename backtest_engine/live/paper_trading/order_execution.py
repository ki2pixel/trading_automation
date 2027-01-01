"""Durable, reconciled execution service for routed Trading 212 orders.

The service implements a write-ahead journal (``paper_order_intents``) around
non-idempotent broker submissions. A broker fill is applied to paper state only
with its confirmed quantity and price; unresolved submissions are never retried
blindly.
"""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

from backtest_engine.live.trading212.client import (
    Trading212OrderUncertainError,
)

logger = logging.getLogger("papertrader")

SOURCE = "trading212"
OPEN_STATUSES = ("RESERVED", "SUBMITTED", "UNKNOWN")
TERMINAL_BROKER_STATUSES = {"FILLED", "CANCELLED", "REJECTED", "REPLACED", "SKIPPED", "NO_POSITION"}
PENDING_BROKER_STATUSES = {"NEW", "CONFIRMED", "LOCAL", "UNCONFIRMED", "PARTIALLY_FILLED", "CANCELLING", "REPLACING"}


def _dec(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default


@dataclass
class OrderOutcome:
    intent_id: str
    status: str
    requested_qty: Decimal
    filled_qty: Decimal = Decimal("0")
    applied_qty: Decimal = Decimal("0")
    fill_price: Optional[Decimal] = None
    broker_order_id: Optional[str] = None
    error: Optional[str] = None
    position_id: Optional[int] = None
    position_qty: Decimal = Decimal("0")
    position_entry_price: Optional[Decimal] = None
    cash_balance: Optional[Decimal] = None
    total_nav: Optional[Decimal] = None


class OrderExecutionService:
    """Coordinates PTC, durable reservation, broker submission and reconciliation."""

    def __init__(self, client: Any) -> None:
        self.client = client

    # ── low-level DB helpers ────────────────────────────────────────────
    @staticmethod
    def _lock_balance(cur: Any) -> tuple[Decimal, Decimal]:
        cur.execute(
            "SELECT paper_cash_balance, total_nav FROM paper_portfolio_balance "
            "WHERE source = %s FOR UPDATE",
            (SOURCE,),
        )
        row = cur.fetchone()
        if row is None:
            raise RuntimeError("No paper_portfolio_balance row for trading212")
        return _dec(row[0]), _dec(row[1])

    @staticmethod
    def _reserved_cash(cur: Any) -> Decimal:
        cur.execute(
            "SELECT COALESCE(SUM(reserved_cash), 0) FROM paper_order_intents "
            "WHERE source = %s AND side = 'BUY' AND status IN ('RESERVED','SUBMITTED')",
            (SOURCE,),
        )
        return _dec(cur.fetchone()[0])

    @staticmethod
    def _aggregate_position_qty(cur: Any, asset: str) -> Decimal:
        cur.execute(
            "SELECT COALESCE(SUM(qty), 0) FROM paper_positions WHERE LOWER(asset) = LOWER(%s)",
            (asset,),
        )
        return _dec(cur.fetchone()[0])

    @staticmethod
    def _find_open_intent(cur: Any, asset: str) -> Optional[str]:
        cur.execute(
            "SELECT id::text FROM paper_order_intents "
            "WHERE source = %s AND LOWER(asset) = LOWER(%s) "
            "AND status IN ('RESERVED','SUBMITTED','UNKNOWN') LIMIT 1",
            (SOURCE, asset),
        )
        row = cur.fetchone()
        return row[0] if row else None

    @staticmethod
    def _intent_row(cur: Any, intent_id: str) -> Optional[dict]:
        cur.execute(
            "SELECT id::text, asset, broker_ticker, strategy_name, timeframe, side, "
            "requested_qty, reserved_cash, status, broker_order_id, filled_qty, "
            "applied_qty, fill_price, exit_reason, error, created_at, updated_at "
            "FROM paper_order_intents WHERE id = %s::uuid FOR UPDATE",
            (intent_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cols = [
            "id", "asset", "broker_ticker", "strategy_name", "timeframe", "side",
            "requested_qty", "reserved_cash", "status", "broker_order_id",
            "filled_qty", "applied_qty", "fill_price", "exit_reason", "error",
            "created_at", "updated_at",
        ]
        return dict(zip(cols, row))

    @staticmethod
    def _balance_snapshot(cur: Any) -> tuple[Decimal, Decimal]:
        cur.execute(
            "SELECT paper_cash_balance, total_nav FROM paper_portfolio_balance WHERE source = %s",
            (SOURCE,),
        )
        row = cur.fetchone()
        return (_dec(row[0]), _dec(row[1])) if row else (Decimal("0"), Decimal("0"))

    @staticmethod
    def _position_snapshot(cur: Any, asset: str, strategy_name: Any, timeframe: Any) -> tuple[Optional[int], Decimal, Optional[Decimal]]:
        cur.execute(
            "SELECT id, qty, entry_price FROM paper_positions "
            "WHERE LOWER(asset) = LOWER(%s) AND strategy_name = %s AND timeframe = %s",
            (asset, strategy_name, timeframe),
        )
        row = cur.fetchone()
        if not row:
            return None, Decimal("0"), None
        return int(row[0]), _dec(row[1]), _dec(row[2])

    # ── submission ──────────────────────────────────────────────────────
    def submit_order(
        self,
        conn: Any,
        *,
        side: str,
        asset: str,
        broker_ticker: str,
        strategy_name: str,
        timeframe: str,
        quantity: Decimal,
        price: Decimal,
        reference_price: Decimal,
        exit_reason: Optional[str] = None,
        allow_when_suspended: bool = False,
    ) -> OrderOutcome:
        side = side.upper()
        if side not in ("BUY", "SELL"):
            raise ValueError(f"Unsupported order side: {side}")
        quantity = _dec(quantity)
        price = _dec(price)
        reference_price = _dec(reference_price)
        if quantity <= 0 or price <= 0 or reference_price <= 0:
            return OrderOutcome(
                intent_id="", status="FAILED", requested_qty=quantity,
                error="Quantity, price and reference price must be strictly positive",
            )

        intent_id = str(uuid.uuid4())
        try:
            with conn.cursor() as cur:
                open_intent = self._find_open_intent(cur, asset)
                if open_intent:
                    conn.rollback()
                    return OrderOutcome(
                        intent_id=open_intent, status="FAILED", requested_qty=quantity,
                        error=f"An order intent is already open for {asset} ({open_intent})",
                    )

                cash, nav = self._lock_balance(cur)
                aggregate_qty = self._aggregate_position_qty(cur, asset)

                if side == "BUY":
                    reserved = self._reserved_cash(cur)
                    available = cash - reserved
                    required = quantity * price
                    if required > available:
                        conn.rollback()
                        return OrderOutcome(
                            intent_id="", status="FAILED", requested_qty=quantity,
                            error=f"Insufficient unreserved cash: required={required}, available={available}",
                            cash_balance=cash, total_nav=nav,
                        )
                    reserved_cash = required
                else:
                    cur.execute(
                        "SELECT id, qty FROM paper_positions "
                        "WHERE LOWER(asset) = LOWER(%s) AND strategy_name = %s AND timeframe = %s FOR UPDATE",
                        (asset, strategy_name, timeframe),
                    )
                    pos = cur.fetchone()
                    if not pos:
                        conn.rollback()
                        return OrderOutcome(
                            intent_id="", status="FAILED", requested_qty=quantity,
                            error=f"Position {asset}/{strategy_name}/{timeframe} no longer exists",
                            cash_balance=cash, total_nav=nav,
                        )
                    reserved_cash = Decimal("0")

                cur.execute(
                    "INSERT INTO paper_order_intents "
                    "(id, source, asset, broker_ticker, strategy_name, timeframe, side, "
                    " requested_qty, reserved_cash, status, exit_reason) "
                    "VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, 'RESERVED', %s)",
                    (
                        intent_id, SOURCE, asset, broker_ticker, strategy_name, timeframe,
                        side, quantity, reserved_cash, exit_reason,
                    ),
                )
            conn.commit()

            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE paper_order_intents SET status = 'SUBMITTED', updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = %s::uuid",
                    (intent_id,),
                )
            conn.commit()
        except Exception as db_exc:
            conn.rollback()
            logger.exception("[OrderExecution] Failed to reserve order intent for %s", asset)
            return OrderOutcome(
                intent_id=intent_id, status="FAILED", requested_qty=quantity,
                error=f"DB reservation failed: {db_exc}",
            )

        if not allow_when_suspended:
            try:
                from backtest_engine.live.kill_switch import get_kill_switch_status
                kill_switch_status = get_kill_switch_status()
                suspended = kill_switch_status.suspended
                suspension_detail = f"{kill_switch_status.source}: {kill_switch_status.reason}"
            except Exception as exc:
                logger.exception("[OrderExecution] Kill Switch pre-order check failed closed")
                suspended = True
                suspension_detail = f"kill switch unavailable: {type(exc).__name__}"
            if suspended:
                return self._mark_intent_error(
                    conn,
                    intent_id,
                    quantity,
                    "FAILED",
                    f"Order blocked by Kill Switch ({suspension_detail})",
                )

        signed_qty = quantity if side == "BUY" else -quantity
        try:
            result = self.client.place_market_order(
                ticker=broker_ticker,
                quantity=signed_qty,
                client_order_id=intent_id,
                reference_price=reference_price,
                current_nav=nav,
                current_position_qty=aggregate_qty,
                price=price,
                require_lock=True,
            )
        except Trading212OrderUncertainError as exc:
            return self._mark_intent_error(conn, intent_id, quantity, "UNKNOWN", str(exc))
        except Exception as exc:
            logger.exception("[OrderExecution] Broker submission failed for %s", asset)
            return self._mark_intent_error(conn, intent_id, quantity, "FAILED", str(exc))

        return self._apply_broker_result(conn, intent_id, result)

    def _mark_intent_error(
        self,
        conn: Any,
        intent_id: str,
        requested_qty: Decimal,
        status: str,
        error: str,
    ) -> OrderOutcome:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE paper_order_intents SET status = %s, error = %s, "
                    "reserved_cash = CASE WHEN %s = 'FAILED' THEN 0 ELSE reserved_cash END, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = %s::uuid",
                    (status, error[:2000], status, intent_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            logger.exception("[OrderExecution] Unable to persist intent failure %s", intent_id)
        logger.error("[OrderExecution] Intent %s marked %s: %s", intent_id, status, error)
        return OrderOutcome(
            intent_id=intent_id,
            status="UNCERTAIN" if status == "UNKNOWN" else "FAILED",
            requested_qty=requested_qty,
            error=error,
        )

    def _apply_broker_result(self, conn: Any, intent_id: str, result: Dict[str, Any]) -> OrderOutcome:
        broker_status = str(result.get("broker_status") or result.get("status") or "UNKNOWN").upper()
        result_status = str(result.get("status") or "UNKNOWN").upper()
        broker_filled = _dec(result.get("filled_quantity", 0))
        fill_price_raw = result.get("fill_price")
        broker_order_id = result.get("id")
        broker_order_id = str(broker_order_id) if broker_order_id not in (None, "") else None

        try:
            with conn.cursor() as cur:
                cash, nav = self._lock_balance(cur)
                intent = self._intent_row(cur, intent_id)
                if intent is None:
                    conn.rollback()
                    return OrderOutcome(
                        intent_id=intent_id, status="FAILED", requested_qty=Decimal("0"),
                        error="Order intent disappeared before finalization",
                    )

                requested = _dec(intent["requested_qty"])
                applied_before = _dec(intent["applied_qty"])
                reserved_cash = _dec(intent["reserved_cash"])
                side = str(intent["side"]).upper()
                delta = max(Decimal("0"), broker_filled - applied_before)
                applied_now = Decimal("0")
                applied_total = applied_before
                fill_price = _dec(fill_price_raw) if fill_price_raw is not None else _dec(intent["fill_price"])
                error_text = intent["error"]
                reconciliation_required = delta > requested

                if delta > 0 and fill_price <= 0:
                    # A confirmed fill without a usable price must not corrupt accounting.
                    intent_status = "UNKNOWN"
                    error_text = "Confirmed broker fill without fill price; manual reconciliation required"
                    cur.execute(
                        "UPDATE paper_order_intents SET status = %s, broker_order_id = COALESCE(%s, broker_order_id), "
                        "filled_qty = %s, error = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s::uuid",
                        (intent_status, broker_order_id, broker_filled, error_text, intent_id),
                    )
                    conn.commit()
                    return OrderOutcome(
                        intent_id=intent_id, status="UNCERTAIN", requested_qty=requested,
                        filled_qty=broker_filled, applied_qty=Decimal("0"),
                        broker_order_id=broker_order_id, error=error_text,
                        cash_balance=cash, total_nav=nav,
                    )

                if delta > 0:
                    if side == "BUY":
                        actual_cost = delta * fill_price
                        if actual_cost > cash:
                            reconciliation_required = True
                            error_text = (
                                f"Broker fill cost {actual_cost} exceeded paper cash {cash}; "
                                "cash clamped to zero, manual reconciliation required"
                            )
                        cur.execute(
                            "SELECT id, qty, entry_price FROM paper_positions "
                            "WHERE LOWER(asset) = LOWER(%s) AND strategy_name = %s AND timeframe = %s FOR UPDATE",
                            (intent["asset"], intent["strategy_name"], intent["timeframe"]),
                        )
                        pos_row = cur.fetchone()
                        if pos_row:
                            pos_id = int(pos_row[0])
                            old_qty = _dec(pos_row[1])
                            old_entry = _dec(pos_row[2])
                            new_qty = old_qty + delta
                            new_entry = (old_entry * old_qty + fill_price * delta) / new_qty
                            cur.execute(
                                "UPDATE paper_positions SET qty = %s, entry_price = %s, current_price = %s, "
                                "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                                (new_qty, new_entry, fill_price, pos_id),
                            )
                            position_entry = new_entry
                        else:
                            cur.execute(
                                "INSERT INTO paper_positions "
                                "(asset, strategy_name, timeframe, qty, entry_price, current_price, pnl, updated_at, opened_at) "
                                "VALUES (%s, %s, %s, %s, %s, %s, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) RETURNING id",
                                (intent["asset"], intent["strategy_name"], intent["timeframe"], delta, fill_price, fill_price),
                            )
                            pos_id = int(cur.fetchone()[0])
                            position_entry = fill_price
                        cur.execute(
                            "UPDATE paper_portfolio_balance SET paper_cash_balance = GREATEST(0, paper_cash_balance - %s), "
                            "allocated_balance = allocated_balance + %s, last_updated = CURRENT_TIMESTAMP "
                            "WHERE source = %s",
                            (actual_cost, actual_cost, SOURCE),
                        )
                        cur.execute(
                            "INSERT INTO paper_transactions (asset, strategy_name, action, qty, price, total_value, timestamp) "
                            "VALUES (%s, %s, 'BUY', %s, %s, %s, CURRENT_TIMESTAMP)",
                            (intent["asset"], intent["strategy_name"], delta, fill_price, actual_cost),
                        )
                        reserved_cash = max(Decimal("0"), reserved_cash - actual_cost)
                        applied_now = delta
                        applied_total = applied_before + delta

                    else:  # SELL
                        cur.execute(
                            "SELECT id, qty, entry_price FROM paper_positions "
                            "WHERE LOWER(asset) = LOWER(%s) AND strategy_name = %s AND timeframe = %s FOR UPDATE",
                            (intent["asset"], intent["strategy_name"], intent["timeframe"]),
                        )
                        pos_row = cur.fetchone()
                        if not pos_row:
                            intent_status = "UNKNOWN"
                            error_text = "Broker fill without matching paper position; manual reconciliation required"
                            cur.execute(
                                "UPDATE paper_order_intents SET status = %s, broker_order_id = COALESCE(%s, broker_order_id), "
                                "filled_qty = %s, fill_price = %s, error = %s, updated_at = CURRENT_TIMESTAMP "
                                "WHERE id = %s::uuid",
                                (intent_status, broker_order_id, broker_filled, fill_price, error_text, intent_id),
                            )
                            conn.commit()
                            return OrderOutcome(
                                intent_id=intent_id, status="UNCERTAIN", requested_qty=requested,
                                filled_qty=broker_filled, broker_order_id=broker_order_id,
                                error=error_text, cash_balance=cash, total_nav=nav,
                            )

                        pos_id = int(pos_row[0])
                        pos_qty = _dec(pos_row[1])
                        entry_price = _dec(pos_row[2])
                        apply_qty = min(delta, pos_qty)
                        if apply_qty < delta:
                            reconciliation_required = True
                            error_text = (
                                f"Broker filled {delta} but paper position only held {pos_qty}; "
                                "residual exposure requires manual reconciliation"
                            )
                        revenue = apply_qty * fill_price
                        remaining = pos_qty - apply_qty
                        if remaining <= Decimal("1e-12"):
                            cur.execute("DELETE FROM paper_positions WHERE id = %s", (pos_id,))
                        else:
                            cur.execute(
                                "UPDATE paper_positions SET qty = %s, current_price = %s, "
                                "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                                (remaining, fill_price, pos_id),
                            )
                        cur.execute(
                            "UPDATE paper_portfolio_balance SET paper_cash_balance = paper_cash_balance + %s, "
                            "allocated_balance = GREATEST(0, allocated_balance - %s), last_updated = CURRENT_TIMESTAMP "
                            "WHERE source = %s",
                            (revenue, apply_qty * entry_price, SOURCE),
                        )
                        cur.execute(
                            "INSERT INTO paper_transactions "
                            "(asset, strategy_name, action, qty, price, total_value, exit_reason, timestamp) "
                            "VALUES (%s, %s, 'SELL', %s, %s, %s, %s, CURRENT_TIMESTAMP)",
                            (
                                intent["asset"], intent["strategy_name"], apply_qty, fill_price,
                                revenue, intent["exit_reason"] or "ROUTED_EXIT",
                            ),
                        )
                        reserved_cash = Decimal("0")
                        applied_now = apply_qty
                        applied_total = applied_before + apply_qty

                # Determine terminal vs still-pending intent status.
                is_pending = (
                    broker_status in PENDING_BROKER_STATUSES
                    or result_status in ("PENDING", "PARTIALLY_FILLED")
                )
                if is_pending:
                    new_status = "SUBMITTED"
                elif broker_status in ("CANCELLED", "REJECTED", "REPLACED", "SKIPPED", "NO_POSITION") or result_status in ("CANCELLED", "REJECTED", "SKIPPED", "FAILED"):
                    new_status = "PARTIAL" if applied_total > 0 else "FAILED"
                elif broker_status == "FILLED" or result_status == "FILLED":
                    new_status = "FILLED" if applied_total >= requested else "PARTIAL"
                else:
                    new_status = "UNKNOWN" if broker_filled > 0 else "SUBMITTED"
                if reconciliation_required:
                    new_status = "UNKNOWN"

                if new_status not in ("SUBMITTED",):
                    reserved_cash = Decimal("0")

                cur.execute(
                    "UPDATE paper_order_intents SET status = %s, broker_order_id = COALESCE(%s, broker_order_id), "
                    "filled_qty = %s, applied_qty = %s, fill_price = COALESCE(%s, fill_price), "
                    "reserved_cash = %s, error = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s::uuid",
                    (
                        new_status, broker_order_id, max(broker_filled, applied_total),
                        applied_total, fill_price if fill_price > 0 else None,
                        reserved_cash, error_text, intent_id,
                    ),
                )

                cur.execute(
                    "SELECT paper_cash_balance, total_nav FROM paper_portfolio_balance WHERE source = %s",
                    (SOURCE,),
                )
                bal = cur.fetchone()
                cash_after, nav_after = (_dec(bal[0]), _dec(bal[1])) if bal else (cash, nav)
                pos_id, pos_qty, pos_entry = self._position_snapshot(
                    cur, intent["asset"], intent["strategy_name"], intent["timeframe"]
                )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            logger.exception("[OrderExecution] Failed to finalize intent %s", intent_id)
            return OrderOutcome(
                intent_id=intent_id,
                status="UNCERTAIN",
                requested_qty=_dec(result.get("requested_quantity", 0)),
                filled_qty=broker_filled,
                fill_price=_dec(fill_price_raw) if fill_price_raw is not None else None,
                broker_order_id=broker_order_id,
                error=f"Finalization error: {exc}",
            )

        outcome_status = {
            "FILLED": "FILLED",
            "PARTIAL": "PARTIAL",
            "FAILED": "FAILED",
            "UNKNOWN": "UNCERTAIN",
            "SUBMITTED": "PENDING" if applied_now == 0 else "PARTIAL",
        }.get(new_status, "UNCERTAIN")
        return OrderOutcome(
            intent_id=intent_id,
            status=outcome_status,
            requested_qty=requested,
            filled_qty=max(broker_filled, applied_total),
            applied_qty=applied_now,
            fill_price=fill_price if fill_price > 0 else None,
            broker_order_id=broker_order_id,
            error=error_text,
            position_id=pos_id,
            position_qty=pos_qty,
            position_entry_price=pos_entry,
            cash_balance=cash_after,
            total_nav=nav_after,
        )

    # ── reconciliation ──────────────────────────────────────────────────
    def reconcile_pending_intents(self, conn: Any) -> List[OrderOutcome]:
        outcomes: List[OrderOutcome] = []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id::text, side, broker_ticker, requested_qty, status, broker_order_id, "
                    "created_at, updated_at FROM paper_order_intents "
                    "WHERE source = %s AND status IN ('RESERVED','SUBMITTED','UNKNOWN') "
                    "ORDER BY created_at ASC",
                    (SOURCE,),
                )
                rows = cur.fetchall()
            conn.commit()
        except Exception:
            conn.rollback()
            logger.exception("[OrderExecution] Unable to list pending intents")
            return outcomes

        now = datetime.now(timezone.utc)
        for row in rows:
            intent_id, side, broker_ticker, requested_qty, status, broker_order_id, created_at, updated_at = row
            if created_at and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            if updated_at and updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            requested = _dec(requested_qty)

            if status == "RESERVED":
                if created_at and now - created_at > timedelta(seconds=60):
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE paper_order_intents SET status='FAILED', reserved_cash=0, "
                            "error='Abandoned reservation before broker submission', updated_at=CURRENT_TIMESTAMP "
                            "WHERE id = %s::uuid AND status='RESERVED'",
                            (intent_id,),
                        )
                    conn.commit()
                continue

            if status == "UNKNOWN" and updated_at and now - updated_at < timedelta(seconds=30):
                continue

            order: Optional[Dict[str, Any]] = None
            try:
                if broker_order_id:
                    try:
                        fetched = self.client.get_order(str(broker_order_id))
                    except Exception:
                        fetched = {}
                    if not fetched or not fetched.get("status"):
                        history_finder = getattr(self.client, "find_order_by_id_history", None)
                        if callable(history_finder):
                            fetched = history_finder(str(broker_order_id))
                    if fetched and fetched.get("status"):
                        order = fetched
                elif created_at:
                    order = self.client._find_matching_order(
                        broker_ticker, side, requested, created_at
                    )
            except Exception as exc:
                logger.warning(
                    "[OrderExecution] Reconciliation query failed for intent %s: %s",
                    intent_id, exc,
                )

            if order is None:
                if status == "SUBMITTED" and created_at and now - created_at > timedelta(seconds=60):
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE paper_order_intents SET status='UNKNOWN', "
                            "error='Broker outcome unresolved; blocking instrument until manual reconciliation', "
                            "updated_at=CURRENT_TIMESTAMP WHERE id = %s::uuid AND status='SUBMITTED'",
                            (intent_id,),
                        )
                    conn.commit()
                    logger.critical(
                        "[OrderExecution] Intent %s for %s remains UNKNOWN; new orders on this asset are blocked.",
                        intent_id, broker_ticker,
                    )
                continue

            signed = requested if side == "BUY" else -requested
            normalized = self.client._normalize_order_result(order, signed, reconciled=True)
            if normalized.get("status") in ("FILLED", "PARTIALLY_FILLED"):
                normalized = self.client._enrich_fill_price(normalized)
            outcome = self._apply_broker_result(conn, intent_id, normalized)
            outcomes.append(outcome)
        return outcomes


def execute_panic_liquidation(
    client: Any,
    resolver: Any,
    *,
    max_price_age_seconds: int = 180,
) -> Dict[str, Any]:
    """Cancel pending orders, liquidate every paper position on the broker, then update DB.

    No paper row is deleted without a confirmed broker fill. Any incomplete
    liquidation is returned as a failure so the dashboard cannot report success
    while real exposure remains.
    """
    from backtest_engine.live.connection import get_db_connection

    cancel_report = client.cancel_pending_orders()
    if cancel_report.get("failures"):
        return {
            "status": "failure",
            "stage": "cancel_pending_orders",
            "cancel_report": cancel_report,
            "closed_positions_count": 0,
            "failed_positions": [],
        }

    service = OrderExecutionService(client)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, asset, strategy_name, timeframe, qty, entry_price, current_price "
                "FROM paper_positions ORDER BY id"
            )
            positions = cur.fetchall()
            cur.execute("SELECT LOWER(ticker), price, updated_at FROM live_prices")
            price_rows = cur.fetchall()
            cur.execute("SELECT total_nav FROM paper_portfolio_balance WHERE source = %s", (SOURCE,))
            nav_row = cur.fetchone()

        if not positions:
            return {
                "status": "success",
                "closed_positions_count": 0,
                "closed_assets": [],
                "failed_positions": [],
                "cancel_report": cancel_report,
            }

        now = datetime.now(timezone.utc)
        prices: Dict[str, tuple[Decimal, Any]] = {}
        for ticker, price, updated_at in price_rows:
            if updated_at and updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            prices[str(ticker).lower()] = (_dec(price), updated_at)

        stale_assets = []
        for _pid, asset, _strategy, _tf, _qty, _entry, _current in positions:
            price_entry = prices.get(asset.lower())
            if price_entry is None or price_entry[1] is None or now - price_entry[1] > timedelta(seconds=max_price_age_seconds):
                stale_assets.append(asset)
        if stale_assets:
            return {
                "status": "failure",
                "stage": "fresh_price_check",
                "error": "Missing or stale live price for: " + ", ".join(sorted(set(stale_assets))),
                "closed_positions_count": 0,
                "failed_positions": [],
                "cancel_report": cancel_report,
            }

        closed_count = 0
        closed_assets: List[str] = []
        failed_positions: List[Dict[str, Any]] = []
        for pos_id, asset, strategy_name, timeframe, qty, entry_price, current_price in positions:
            price = prices[asset.lower()][0]
            if price <= 0:
                price = _dec(current_price)
            try:
                broker_ticker = resolver.resolve(asset)
            except Exception as exc:
                failed_positions.append({"asset": asset, "strategy_name": strategy_name, "error": f"Ticker resolution failed: {exc}"})
                continue
            outcome = service.submit_order(
                conn,
                side="SELL",
                asset=asset,
                broker_ticker=broker_ticker,
                strategy_name=strategy_name,
                timeframe=timeframe,
                quantity=_dec(qty),
                price=price,
                reference_price=price,
                exit_reason="PANIC_CLOSE",
                allow_when_suspended=True,
            )
            if outcome.status == "FILLED" and outcome.position_qty <= Decimal("0"):
                closed_count += 1
                closed_assets.append(asset)
            else:
                failed_positions.append({
                    "asset": asset,
                    "strategy_name": strategy_name,
                    "timeframe": timeframe,
                    "position_id": pos_id,
                    "status": outcome.status,
                    "filled_qty": float(outcome.filled_qty),
                    "remaining_qty": float(outcome.position_qty),
                    "error": outcome.error,
                })

        with conn.cursor() as cur:
            cur.execute(
                "UPDATE paper_portfolio_balance b SET total_nav = b.paper_cash_balance + "
                "COALESCE((SELECT SUM(p.qty * p.current_price) FROM paper_positions p), 0), "
                "last_updated = CURRENT_TIMESTAMP WHERE b.source = %s",
                (SOURCE,),
            )
        conn.commit()

    return {
        "status": "success" if not failed_positions else "partial_failure",
        "closed_positions_count": closed_count,
        "closed_assets": closed_assets,
        "failed_positions": failed_positions,
        "cancel_report": cancel_report,
    }
