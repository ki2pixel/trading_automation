"""Tests unitaires du script one-shot de purge crypto/Bybit.

Table de perspectives de test (partitionnement d'équivalence / valeurs limites) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
|---|---|---|---|---|
| TC-N-01 | Aucun blocage, sans `--confirm` | Équivalence – dry-run nominal | Retour 0, `rollback()`, aucun `DELETE`/`DROP` | Aucune écriture |
| TC-N-02 | Aucun blocage, avec `--confirm` | Équivalence – purge nominale | Retour 0, `_purge()` appelé, `commit()` unique | Transactionnel |
| TC-N-03 | `_purge()` avec compteurs `rowcount` non nuls | Équivalence – suppression | Compteurs retournés + DROP tables/colonne + `schema_version=6` | Idempotent |
| TC-N-04 | `_collect_counts()` avec tables de conversion présentes | Équivalence – inventaire complet | 9 compteurs dont compteurs conversion non nuls | Pré-audit |
| TC-N-05 | `_collect_blockers()` avec position/config/solde non nuls | Équivalence – détection blocages | Dictionnaire des 3 blocages exacts | Fail-closed |
| TC-B-01 | Blocage ouvert, `--confirm --force` | Limite – override explicite | Retour 0, `_purge()` appelé, `commit()` | Force documenté |
| TC-B-02 | Tables de conversion absentes | Limite – schéma déjà purgé | Compteurs conversion à 0 sans `SELECT COUNT` | Rerun sûr |
| TC-B-03 | Rerun `_purge()` avec `rowcount=0` | Limite – idempotence | `schema_version=6` inséré avec `ON CONFLICT DO NOTHING` | Aucun doublon |
| TC-E-01 | Blocage sans `--confirm` ni `--force` | Erreur – fail-closed | Retour 2, `rollback()`, `_purge()` non appelé | Refus par défaut |
| TC-E-02 | Blocage avec `--force` seul (sans `--confirm`) | Erreur – confirmation requise | Retour 0 dry-run, `rollback()`, `_purge()` non appelé | `--force` n'exécute pas |
| TC-E-03 | Blocage avec `--confirm` seul | Erreur – blocage actif | Retour 2, `rollback()`, `commit()` non appelé | Inspection requise |
"""

import sys
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from scripts import purge_crypto_legacy_data as purge


def _make_conn():
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = MagicMock()
    return conn


def _run_main(monkeypatch: pytest.MonkeyPatch, conn: MagicMock, argv: list[str]) -> int:
    @contextmanager
    def _fake_get_db_connection():
        yield conn

    monkeypatch.setattr(sys, "argv", ["purge_crypto_legacy_data.py", *argv])
    with patch.object(purge, "get_db_connection", side_effect=_fake_get_db_connection):
        return purge.main()


def test_dry_run_without_confirm_does_not_mutate(monkeypatch):
    # Given: Aucun blocage et aucune confirmation CLI
    conn = _make_conn()
    with (
        patch.object(purge, "_collect_counts", return_value={"paper_positions": 0}),
        patch.object(purge, "_collect_blockers", return_value={"open_crypto_positions": 0}),
        patch.object(purge, "_purge") as mock_purge,
    ):
        # When: main() s'exécute en dry-run
        rc = _run_main(monkeypatch, conn, [])

    # Then: rollback sans commit ni purge
    assert rc == 0
    mock_purge.assert_not_called()
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


def test_confirmed_purge_without_blockers_commits_once(monkeypatch):
    # Given: Aucun blocage et --confirm fourni
    conn = _make_conn()
    expected_deleted = {"paper_transactions": 12, "live_candles_1m": 34}
    with (
        patch.object(purge, "_collect_counts", return_value={"paper_transactions": 12}),
        patch.object(purge, "_collect_blockers", return_value={"open_crypto_positions": 0}),
        patch.object(purge, "_purge", return_value=expected_deleted) as mock_purge,
    ):
        # When: main() exécute la purge
        rc = _run_main(monkeypatch, conn, ["--confirm"])

    # Then: purge exécutée puis commit transactionnel unique
    assert rc == 0
    mock_purge.assert_called_once()
    conn.commit.assert_called_once()
    conn.rollback.assert_not_called()


def test_purge_executes_deletes_drops_and_records_schema_v6():
    # Given: Un curseur SQL mocké avec des rowcounts déterministes
    cur = MagicMock()
    cur.rowcount = 3

    # When: _purge() s'exécute
    deleted = purge._purge(cur)

    # Then: toutes les tables ciblées sont purgées avec leurs compteurs
    executed_sql = [call.args[0] for call in cur.execute.call_args_list]
    for table in (
        "paper_transactions",
        "paper_evaluations",
        "paper_positions",
        "paper_strategy_configs",
        "live_prices",
        "live_candles_1m",
        "paper_portfolio_balance",
    ):
        assert any(table in sql and "DELETE FROM" in sql for sql in executed_sql)
        assert deleted[table] == 3
    assert any("DROP TABLE IF EXISTS conversion_accumulator" == sql for sql in executed_sql)
    assert any("DROP TABLE IF EXISTS conversion_audit_log" == sql for sql in executed_sql)
    assert any("DROP COLUMN IF EXISTS secured_balance" in sql for sql in executed_sql)
    schema_insert = cur.execute.call_args_list[-1]
    assert "INSERT INTO schema_version" in schema_insert.args[0]
    assert schema_insert.args[1] == (purge.SCHEMA_VERSION, purge.SCHEMA_DESCRIPTION)
    assert "ON CONFLICT (version) DO NOTHING" in schema_insert.args[0]


def test_force_with_confirm_overrides_blockers(monkeypatch):
    # Given: Un blocage actif mais --force et --confirm explicites
    conn = _make_conn()
    with (
        patch.object(purge, "_collect_counts", return_value={"paper_positions": 1}),
        patch.object(purge, "_collect_blockers", return_value={"open_crypto_positions": 1}),
        patch.object(purge, "_purge", return_value={"paper_positions": 1}) as mock_purge,
    ):
        # When: main() s'exécute avec les deux drapeaux
        rc = _run_main(monkeypatch, conn, ["--confirm", "--force"])

    # Then: la purge est autorisée et commitée
    assert rc == 0
    mock_purge.assert_called_once()
    conn.commit.assert_called_once()


def test_collect_counts_and_blockers_report_present_tables_and_rows():
    # Given: Toutes les tables présentes avec des lignes historiques crypto/Bybit
    cur = MagicMock()
    cur.fetchone.side_effect = [
        (2,), (1,), (5,), (4,), (3,), (6,), (1,),  # 7 tables principales
        (7,), (8,),                                  # 2 tables de conversion
    ]

    # When: _collect_counts() inventorie la base
    with patch.object(purge, "_table_exists", return_value=True):
        counts = purge._collect_counts(cur)

    # Then: tous les compteurs sont rapportés
    assert counts == {
        "paper_positions": 2,
        "paper_strategy_configs": 1,
        "paper_transactions": 5,
        "paper_evaluations": 4,
        "live_prices": 3,
        "live_candles_1m": 6,
        "paper_portfolio_balance": 1,
        "conversion_accumulator": 7,
        "conversion_audit_log": 8,
    }

    # Given: 1 position crypto, 0 config active, 2 lignes de solde Bybit financées
    cur.fetchone.side_effect = [(1,), (0,), (2,)]

    # When: _collect_blockers() évalue les conditions bloquantes
    blockers = purge._collect_blockers(cur)

    # Then: les trois compteurs de blocage sont exacts
    assert blockers == {
        "open_crypto_positions": 1,
        "active_crypto_configs": 0,
        "funded_bybit_balance_rows": 2,
    }

    # Given: La table cible existe
    cur.fetchone.side_effect = [(True,)]

    # When: _table_exists() interroge to_regclass
    exists = purge._table_exists(cur, "conversion_accumulator")

    # Then: le nom qualifié public.<table> est utilisé
    assert exists is True
    assert cur.execute.call_args.args == (
        "SELECT to_regclass(%s) IS NOT NULL",
        ("public.conversion_accumulator",),
    )


def test_counts_ignore_missing_conversion_tables():
    # Given: Les tables de conversion n'existent plus
    cur = MagicMock()
    cur.fetchone.side_effect = [(0,)] * 7

    # When: _collect_counts() interroge le schéma
    with patch.object(purge, "_table_exists", return_value=False):
        counts = purge._collect_counts(cur)

    # Then: compteurs conversion à zéro sans requête COUNT sur tables absentes
    assert counts["conversion_accumulator"] == 0
    assert counts["conversion_audit_log"] == 0
    executed_sql = [call.args[0] for call in cur.execute.call_args_list]
    assert not any("FROM conversion_accumulator" in sql for sql in executed_sql)
    assert not any("FROM conversion_audit_log" in sql for sql in executed_sql)


def test_purge_rerun_with_zero_rows_still_records_schema_v6():
    # Given: Une base déjà purgée (aucune ligne supprimée)
    cur = MagicMock()
    cur.rowcount = 0

    # When: _purge() est rejoué
    deleted = purge._purge(cur)

    # Then: compteurs à zéro et enregistrement v6 idempotent
    assert all(value == 0 for value in deleted.values())
    insert_calls = [
        call for call in cur.execute.call_args_list
        if "INSERT INTO schema_version" in call.args[0]
    ]
    assert len(insert_calls) == 1
    assert insert_calls[0].args[1] == (6, purge.SCHEMA_DESCRIPTION)
    assert "ON CONFLICT (version) DO NOTHING" in insert_calls[0].args[0]


def test_blockers_abort_without_confirm_or_force(monkeypatch):
    # Given: Une position crypto ouverte et aucun drapeau
    conn = _make_conn()
    with (
        patch.object(purge, "_collect_counts", return_value={"paper_positions": 1}),
        patch.object(purge, "_collect_blockers", return_value={"open_crypto_positions": 1}),
        patch.object(purge, "_purge") as mock_purge,
    ):
        # When: main() détecte le blocage
        rc = _run_main(monkeypatch, conn, [])

    # Then: fail-closed, rollback, aucune suppression
    assert rc == 2
    mock_purge.assert_not_called()
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


def test_force_alone_without_confirm_stays_dry_run(monkeypatch):
    # Given: Un blocage avec --force mais sans --confirm
    conn = _make_conn()
    with (
        patch.object(purge, "_collect_counts", return_value={"paper_positions": 1}),
        patch.object(purge, "_collect_blockers", return_value={"open_crypto_positions": 1}),
        patch.object(purge, "_purge") as mock_purge,
    ):
        # When: main() s'exécute
        rc = _run_main(monkeypatch, conn, ["--force"])

    # Then: --force lève le blocage mais reste dry-run sans --confirm
    assert rc == 0
    mock_purge.assert_not_called()
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


def test_confirm_alone_aborts_on_active_blockers(monkeypatch):
    # Given: Un blocage avec --confirm mais sans --force
    conn = _make_conn()
    with (
        patch.object(purge, "_collect_counts", return_value={"paper_positions": 1}),
        patch.object(purge, "_collect_blockers", return_value={"active_crypto_configs": 2}),
        patch.object(purge, "_purge") as mock_purge,
    ):
        # When: main() s'exécute
        rc = _run_main(monkeypatch, conn, ["--confirm"])

    # Then: refus fail-closed sans commit
    assert rc == 2
    mock_purge.assert_not_called()
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
