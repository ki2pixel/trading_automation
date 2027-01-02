# Execution Guards — Garde-fous d'Exécution Pre-Trade

**TL;DR**: Trois fonctions pures exécutées avant le routage d'ordre : le **Max Entry Price (MEP)** plafonne le prix d'entrée par rapport au close de la veille (avec repli statique), l'**ATR Gate** bloque les entrées en régime de volatilité compressée, et le **Minimum Holding Period (MHP)** filtre les sorties de signal inverse trop précoces. Les plafonds de prix utilisent `Decimal` (§2.2) tandis que l'ATR reste en `float` vectorisé.

---

Vous avez optimisé une stratégie de breakout sur 3 ans d'historique. Le backtest montre un ratio de Sharpe de 2.1. Vous la déployez en Paper Trading. Dès la première semaine, vous remarquez des entrées aberrantes : un signal BUY sur `NOTd1_EQ` (Novartis EUR sur Xetra, conforme à §2.9) à 98.50 EUR alors que le close précédent était à 87.20 EUR (+13% de gap). Votre stratégie entre, le prix se normalise, et vous encaissez une perte immédiate sur un trade qui n'aurait jamais dû être exécuté.

Le problème ? Votre stop-loss et votre sizing étaient cohérents dans le backtest, mais personne n'avait vérifié le **prix d'entrée**, le **régime de volatilité courant** ni la **durée minimale de détention** avant d'autoriser l'ordre. [execution_guards.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/paper_trading/execution_guards.py) regroupe ces trois garde-fous sans I/O base de données.

---

## 1. Max Entry Price Guard (MEP)

### Pourquoi ce garde-fou

Le MEP empêche d'entrer sur un actif dont le prix a anormalement gapé par rapport à sa dernière clôture journalière complète. Il protège contre les gaps de week-end européens, les pics intraday transitoires et les données aberrantes.

### Mécanique réelle

Le module expose deux fonctions pures (aucune classe `MaxEntryPriceGuard` ni exception dédiée) :

```python
cap, cap_mode = resolve_max_entry_price(
    df_1m=df_1m,
    static_max=Decimal(str(max_entry_price)),
    buffer_pct=buffer_pct,  # float requis, validé fini et >= 0
    now_utc=now_utc,
    asset=asset,
)
```

- `compute_previous_day_close(df_1m, now_utc, asset="")` rééchantillonne la colonne `close` en `resample("D").last().dropna()`, sélectionne la dernière journée strictement antérieure à `now_utc.date()` et renvoie `Optional[Decimal]`.
- `resolve_max_entry_price(...)` convertit `buffer_pct` (`float`) en `Decimal` (lève `ValueError` si `NaN`, `inf` ou `< 0`) et retourne `(cap, mode)` :
  - `"dynamic"` : `prev_close * (Decimal("1") + buffer_decimal)` quand un close de veille existe;
  - `"static_fallback"` : `static_max` issu de la configuration quand aucun close de veille n'est disponible (repli borné, **pas** de fail-open illimité).
- Dans [signal_executor.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/paper_trading/signal_executor.py), le paramètre `max_entry_price_buffer_pct` prend `0.30` (+30%) par défaut si absent de `indicator_params`.

### Cache thread-safe des closes précédents

```python
_prev_close_cache: dict[Tuple[str, date], Optional[Decimal]] = {}
_prev_close_cache_lock = threading.RLock()
```

- La clé est `(asset.strip().lower(), now_utc.date())` (normalisation canonique §2.7).
- **Seuls les closes non nuls sont mémorisés** : une absence de close de veille n'est jamais mise en cache afin d'éviter de figer le repli statique toute la journée si les bougies arrivent au cycle suivant.
- Les entrées des jours antérieurs (`k[1] < today`) sont purgées sous verrou `RLock`.

---

## 2. ATR Gate — Filtre de Volatilité Minimale

### Pourquoi ce garde-fou

Entrer en position lorsque le marché est figé expose au bruit et aux faux breakouts. L'ATR Gate bloque l'entrée tant que la volatilité courante (ATR de Wilder) reste inférieure à un percentile de son historique récent.

### Mécanique réelle

- `compute_atr_wilder(high, low, close, length)` calcule le True Range puis applique un lissage de Wilder (`ewm(alpha=1.0 / n, adjust=False, min_periods=1).mean()`) en `float` vectorisé. L'ATR **n'alimente pas** le MEP; il est exclusivement consommé par `is_entry_blocked_by_atr_gate`.
- `is_entry_blocked_by_atr_gate(df_closed, *, atr_length=14, lookback=100, percentile=25.0, min_bars=20) -> Optional[bool]` compare la dernière valeur d'ATR au quantile `percentile / 100.0` des `min(lookback, len(atr_series) - 1)` barres **précédentes** (hors barre courante).

| Paramètre | Défaut | Effet |
| :--- | :--- | :--- |
| `atr_gate_enabled` (config) | `True` | Active ou désactive le gate dans `SignalExecutor` |
| `atr_length` | `14` | Période RMA Wilder (lève `ValueError` si `< 1`) |
| `lookback` | `100` | Taille de la fenêtre historique de comparaison |
| `percentile` | `25.0` | Seuil quantile dans `(0, 100)` (`ValueError` hors bornes) |
| `min_bars` | `20` | Nombre minimal de bougies closes; sinon retour `None` (fail-open) |

Comportement tri-état : `True` bloque l'entrée, `False` l'autorise, `None` (historique insuffisant ou ATR `NaN`) applique un **fail-open** journalisé.

---

## 3. Minimum Holding Period Guard (MHP)

### Pourquoi ce garde-fou

Le MHP évite le « flip-flop » immédiat sur les signaux de sortie inverses (`long_exit`) générés par des indicateurs sensibles au bruit. Dans `SignalExecutor`, il s'applique **uniquement** au signal de sortie inverse de la stratégie; les règles `BrokerSimulator` (brackets, trailing stops, safety stops) restent prioritaires et ne sont jamais bloquées.

### Mécanique réelle

```python
def count_bars_since_entry(
    agg_index: pd.DatetimeIndex,
    opened_at: datetime,
    last_closed_time: pd.Timestamp,
) -> int:
    # Normalisation UTC sans écrasement de fuseau existant:
    # tz_localize("UTC") si naïf, sinon tz_convert("UTC")
    after_entry = idx[idx > opened_ts]
    bars = after_entry[after_entry <= last_closed_ts]
    return len(bars)
```

`is_exit_blocked_by_mhp(agg_index, opened_at, last_closed_time, min_holding_bars=3) -> bool` :
- retourne `False` (fail-open) si `min_holding_bars <= 0` ou `opened_at is None` (positions legacy);
- utilise `tz_localize("UTC")` / `tz_convert("UTC")` (jamais `.replace(tzinfo=timezone.utc)`, qui corromptrait un datetime déjà timezone-aware non UTC).

---

## Comparaison ❌/✅ : avec vs sans Execution Guards

### ❌ Sans guards : entrée sur gap et sortie bruitée

```python
# Signal BUY sur NOTd1_EQ à 98.50 EUR (close veille: 87.20 EUR, +13%)
# sans contrôle de plafond ni de volatilité, puis sortie inverse à la bougie suivante
executor.route(signal)  # risque d'exécution hors borne et de flip-flop
```

### ✅ Avec fonctions pures : rejet précoce et repli borné

```python
cap, mode = resolve_max_entry_price(
    df_1m=df_1m,
    static_max=Decimal("100.00"),
    buffer_pct=0.05,
    now_utc=datetime.now(timezone.utc),
    asset="notd1_eq",
)
# → cap=Decimal("91.5600"), mode="dynamic"; 98.50 > 91.56 → REJECTED avant sizing/PTC

blocked = is_entry_blocked_by_atr_gate(df_closed)
# → True si ATR courant < P25, False sinon, None si < 20 bougies closes
```

---

## Trade-offs entre comportements en données manquantes

| Garde-fou | Si donnée absente | Politique | Compromis |
| :--- | :--- | :--- | :--- |
| **MEP** | Pas de close de veille | `static_fallback` (`static_max` config) | Évite de bloquer un nouvel actif tout en gardant un plafond absolu; `None` jamais mis en cache |
| **ATR Gate** | `< min_bars` ou ATR `NaN` | Fail-open (`None`) | Autorise le démarrage à froid sans retarder indûment les entrées |
| **MHP** | `opened_at is None` ou `<= 0` | Fail-open (`False`) | Garantit qu'une position legacy reste toujours vendable |

---

## Intégration dans le pipeline

```text
Signal généré (SignalExecutor)
     │
     ├── [ENTRY] 1. MEP Check (resolve_max_entry_price) → REJECTED si price > cap
     ├── [ENTRY] 2. ATR Gate (is_entry_blocked_by_atr_gate) → REJECTED si True
     ├── [EXIT]  1. MHP Check (is_exit_blocked_by_mhp) sur long_exit uniquement
     ├── [EXIT]  2. BrokerSimulator ExitRules (jamais bloquées par MHP)
     ▼
Sizing Kelly (Decimal) → Pre-Trade Controls (PTC) → Kill Switch → OrderExecutionService
```

---

## Précision financière

| Calcul | Type | Justification (§2.2) |
| :--- | :--- | :--- |
| Plafond MEP (`prev_close`, `buffer_decimal`, `cap`) | `decimal.Decimal` | Comparaisons financières exactes sans dérive binaire |
| ATR Wilder & quantile percentile | `float` (`pd.Series`) | Performance vectorisée Pandas sur la série de bougies closes |

---

## The Golden Rule

> **Règle d'or** : Chaque garde-fou doit rester une fonction pure, sans I/O ni état caché hors cache thread-safe validé; aucune absence transitoire de donnée ne doit figer un repli pour toute la journée.

---

## Références

- **Code source** : [execution_guards.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/paper_trading/execution_guards.py) (268 lignes, 176 LOC de code)
- **Appelant** : [signal_executor.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/paper_trading/signal_executor.py)
- **§2.2 AGENTS.md** : Précision financière (`Decimal` en live/paper)
- **§2.9 AGENTS.md** : Pre-Trade Checks et devise unique EUR (`NOTd1_EQ`)

*Guidé par documentation/SKILL.md — sections: TL;DR, Problem-First, Comparaison, Trade-offs, Golden Rule, Validation ponctuation.*
