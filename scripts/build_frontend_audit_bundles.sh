#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR="${REPO_ROOT}/configs/repomix/frontend_paper_trading"
OUTPUT_DIR="${REPO_ROOT}/audit_bundles"
REPOMIX_BIN="${REPOMIX_BIN:-/home/kidpixel/Téléchargements/repomix-1.20.0/bin/repomix.cjs}"

resolve_node_bin() {
  if [[ -n "${NODE_BIN:-}" ]]; then
    echo "${NODE_BIN}"
    return 0
  fi

  local current_major
  current_major="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
  if [[ "${current_major}" -ge 22 ]]; then
    command -v node
    return 0
  fi

  local preferred="${HOME}/.nvm/versions/node/v22.23.4/bin/node"
  if [[ -x "${preferred}" ]]; then
    echo "${preferred}"
    return 0
  fi

  local candidate
  for candidate in $(ls -1d "${HOME}/.nvm/versions/node"/v2[2-9].*/bin/node "${HOME}/.nvm/versions/node"/v[3-9][0-9].*/bin/node 2>/dev/null | sort -Vr); do
    if [[ -x "${candidate}" ]]; then
      echo "${candidate}"
      return 0
    fi
  done

  echo "ERREUR: Node.js >= 22 introuvable (requis pour Repomix 1.20.0). Definissez NODE_BIN." >&2
  exit 1
}

CLEAN_FIRST=0
ARGS=()
for arg in "$@"; do
  if [[ "${arg}" == "--clean" ]]; then
    CLEAN_FIRST=1
  else
    ARGS+=("${arg}")
  fi
done

NODE_EXEC="$(resolve_node_bin)"
REPOMIX_DIR="$(cd "$(dirname "${REPOMIX_BIN}")/.." && pwd)"

if [[ ! -f "${REPOMIX_BIN}" || ! -f "${REPOMIX_DIR}/lib/cli/cliRun.js" ]]; then
  echo "ERREUR: Repomix 1.20.0 non compile (${REPOMIX_BIN}). Executez 'npm ci && npm run build' dans ${REPOMIX_DIR} avec Node >= 22." >&2
  exit 1
fi

PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="python3"
fi

if [[ "${CLEAN_FIRST}" -eq 1 ]]; then
  if [[ -d "${OUTPUT_DIR}" ]]; then
    RESOLVED_OUT="$(realpath "${OUTPUT_DIR}")"
    RESOLVED_ROOT="$(realpath "${REPO_ROOT}")"
    if [[ "${RESOLVED_OUT}" != "${RESOLVED_ROOT}/audit_bundles" ]]; then
      echo "ERREUR: Cible de nettoyage inattendue: ${RESOLVED_OUT}" >&2
      exit 1
    fi
    find "${RESOLVED_OUT}" -mindepth 1 -maxdepth 2 -delete
    echo "Dossier nettoye: ${RESOLVED_OUT}"
  fi
fi

mkdir -p "${OUTPUT_DIR}"

shopt -s nullglob
ALL_CONFIGS=("${CONFIG_DIR}"/fe_[0-9][0-9]_*.json)
shopt -u nullglob

if [[ "${#ALL_CONFIGS[@]}" -eq 0 ]]; then
  echo "ERREUR: Aucune configuration fe_*.json trouvee dans ${CONFIG_DIR}." >&2
  exit 1
fi

SELECTED_CONFIGS=()
if [[ "${#ARGS[@]}" -eq 0 ]]; then
  SELECTED_CONFIGS=("${ALL_CONFIGS[@]}")
else
  for arg in "${ARGS[@]}"; do
    matched=0
    for cfg in "${ALL_CONFIGS[@]}"; do
      base="$(basename "${cfg}")"
      if [[ "${base}" == "${arg}"* || "${base}" == "${arg}" ]]; then
        SELECTED_CONFIGS+=("${cfg}")
        matched=1
      fi
    done
    if [[ "${matched}" -eq 0 ]]; then
      echo "ERREUR: Aucune configuration trouvee pour '${arg}' dans ${CONFIG_DIR}." >&2
      exit 1
    fi
  done
fi

NODE_VERSION="$("${NODE_EXEC}" -v)"
REPOMIX_VERSION="$("${NODE_EXEC}" "${REPOMIX_BIN}" --version)"

echo "Node: ${NODE_VERSION} (${NODE_EXEC})"
echo "Repomix: ${REPOMIX_VERSION} (${REPOMIX_BIN})"
echo "Generation de ${#SELECTED_CONFIGS[@]} bundle(s) frontend Paper Trading dans ${OUTPUT_DIR}..."
echo

cd "${REPO_ROOT}"
LOG_DIR="${OUTPUT_DIR}/.logs"
mkdir -p "${LOG_DIR}"

for cfg in "${SELECTED_CONFIGS[@]}"; do
  base="$(basename "${cfg}" .json)"
  log_file="${LOG_DIR}/${base}.log"
  echo ">>> [${base}]"
  if ! "${NODE_EXEC}" "${REPOMIX_BIN}" -c "${cfg}" --token-count-tree 1000 2>&1 | tee "${log_file}"; then
    echo "ERREUR: Echec de generation pour ${base} (voir ${log_file})." >&2
    exit 1
  fi
  echo
done

"${PYTHON_BIN}" - "${REPO_ROOT}" "${CONFIG_DIR}" "${OUTPUT_DIR}" "${LOG_DIR}" "${REPOMIX_VERSION}" "${NODE_VERSION}" <<'PY'
import fnmatch
import json
import math
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

repo_root = Path(sys.argv[1])
config_dir = Path(sys.argv[2])
output_dir = Path(sys.argv[3])
log_dir = Path(sys.argv[4])
repomix_version = sys.argv[5]
node_version = sys.argv[6]

configs = sorted(config_dir.glob("fe_[0-9][0-9]_*.json"))

file_tag_re = re.compile(r'<file path="([^"]+)">')
tokens_re = re.compile(r"Total Tokens:\s*([\d,.\s]+)\s*tokens")
files_re = re.compile(r"Total Files:\s*([\d,.\s]+)\s*files")

forbidden_exact = {
    ".env",
    "trading_audit.log",
    "docs/trading212/API/api.json",
    "backtest_engine/web.py",
    "backtest_engine/job_store.py",
    "scripts/build_audit_bundles.sh",
    "scripts/build_frontend_audit_bundles.sh",
}
forbidden_prefixes = (
    "memory-bank/",
    ".agents/",
    "storage/",
    "debug/",
    "docs/beyasian/",
    "docs/recherches/",
    "docs/audit/",
    "ressources/",
    "pine_scripts/",
    "audit_bundles/",
    "configs/repomix/",
    "backtest_engine/web_static/",
)
forbidden_suffixes = (".log", ".db", ".sqlite", ".parquet", ".ico", ".png", ".jpg", ".jpeg", ".xlsx", ".min.js")


def is_compressed(rel_path: str, patterns: list[dict]) -> bool:
    for entry in patterns:
        pat = entry.get("pattern", "")
        if fnmatch.fnmatchcase(rel_path, pat):
            return bool(entry.get("compress")) and not bool(entry.get("directoryStructureOnly"))
    return False


def is_forbidden(rel_path: str) -> bool:
    if rel_path in forbidden_exact:
        return True
    if rel_path.startswith(".env.") and rel_path != ".env.template":
        return True
    if rel_path.startswith(forbidden_prefixes):
        return True
    if "/vendor/" in rel_path or rel_path.startswith("vendor/"):
        return True
    if rel_path.endswith(forbidden_suffixes):
        return True
    return False


rows = []
tokens_by_stem: dict[str, int] = {}
full_locations: dict[str, list[str]] = defaultdict(list)
compressed_locations: dict[str, list[str]] = defaultdict(list)
bundle_full_sets: dict[str, set[str]] = {}
bundle_all_sets: dict[str, set[str]] = {}
forbidden_hits: list[tuple[str, str]] = []
budget_failures: list[tuple[str, int, int]] = []
total_tokens_all = 0

for cfg_path in configs:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    out_rel = cfg["output"]["filePath"]
    out_path = repo_root / out_rel
    if not out_path.exists():
        continue

    base = cfg_path.stem
    patterns = cfg["output"].get("patterns") or []
    budget = cfg["output"].get("tokenBudget")
    content = out_path.read_text(encoding="utf-8")
    paths_in_xml = file_tag_re.findall(content)

    n_full = 0
    n_comp = 0
    full_set: set[str] = set()
    all_set: set[str] = set()
    for rel in paths_in_xml:
        all_set.add(rel)
        if is_forbidden(rel):
            forbidden_hits.append((base, rel))
        if is_compressed(rel, patterns):
            n_comp += 1
            compressed_locations[rel].append(base)
        else:
            n_full += 1
            full_set.add(rel)
            full_locations[rel].append(base)

    bundle_full_sets[base] = full_set
    bundle_all_sets[base] = all_set

    log_file = log_dir / f"{base}.log"
    tokens = None
    files_metric = len(paths_in_xml)
    if log_file.exists():
        log_txt = re.sub(r"\x1b\[[0-9;]*m", "", log_file.read_text(encoding="utf-8"))
        m_tok = tokens_re.search(log_txt)
        if m_tok:
            tokens = int(re.sub(r"[^\d]", "", m_tok.group(1)))
        m_fil = files_re.search(log_txt)
        if m_fil:
            files_metric = int(re.sub(r"[^\d]", "", m_fil.group(1)))

    size_kb = out_path.stat().st_size / 1024.0
    if tokens is not None:
        total_tokens_all += tokens
        tokens_by_stem[base] = tokens
        if budget and tokens > budget:
            budget_failures.append((base, tokens, budget))
        pct = f"{(tokens / budget * 100):.1f}%" if budget else "n/a"
        status = "PASS" if (not budget or tokens <= budget) else "FAIL"
    else:
        pct = "n/a"
        status = "WARN"

    rows.append({
        "stem": base,
        "bundle": out_path.name,
        "files": files_metric,
        "full": n_full,
        "compressed": n_comp,
        "size_kb": size_kb,
        "tokens": tokens,
        "budget": budget,
        "pct": pct,
        "status": status,
    })

security_excluded: list[tuple[str, str]] = []
for cfg_path in configs:
    log_file = log_dir / f"{cfg_path.stem}.log"
    if not log_file.exists():
        continue
    log_txt = re.sub(r"\x1b\[[0-9;]*m", "", log_file.read_text(encoding="utf-8"))
    m_sec = re.search(
        r"suspicious file\(s\) detected and excluded from the output:\s*(.*?)\n\s*These files have been excluded",
        log_txt,
        flags=re.DOTALL,
    )
    if m_sec:
        for line in m_sec.group(1).splitlines():
            m_item = re.match(r"\s*\d+\.\s+(\S+)", line)
            if m_item:
                security_excluded.append((cfg_path.stem, m_item.group(1)))

security_excluded_paths = {rel for _, rel in security_excluded}

# Completeness check for Paper Trading UI source files inside fe_01
tracked = subprocess.check_output(["git", "ls-files"], cwd=repo_root).decode().splitlines()
ui_expected = sorted(
    f
    for f in tracked
    if f.startswith("backtest_engine/live/paper_trading/static/")
    and "/vendor/" not in f
    and not f.endswith((".min.js", ".ico", ".png", ".jpg", ".jpeg"))
)

fe01_stem = "fe_01_paper_frontend_ui"
missing_ui: list[str] = []
if fe01_stem in bundle_full_sets:
    missing_ui = sorted(
        f for f in ui_expected if f not in bundle_full_sets[fe01_stem] and f not in security_excluded_paths
    )

# Completeness check for explicit non-glob include entries in generated bundles
missing_configured: list[tuple[str, str]] = []
for cfg_path in configs:
    base = cfg_path.stem
    if base not in bundle_all_sets:
        continue
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    for inc in cfg.get("include", []):
        if any(ch in inc for ch in "*?[]"):
            continue
        if inc not in bundle_all_sets[base] and inc not in security_excluded_paths:
            missing_configured.append((base, inc))

dup_full = sorted((f, locs) for f, locs in full_locations.items() if len(locs) > 1)

def fmt_k(val: int) -> str:
    return f"~{math.ceil(val / 1000)} K"

t_fe01 = tokens_by_stem.get("fe_01_paper_frontend_ui", 0)
t_fe02 = tokens_by_stem.get("fe_02_paper_api_and_security_contract", 0)
t_fe03 = tokens_by_stem.get("fe_03_paper_frontend_tests_and_docs", 0)
p1_total = t_fe01 + t_fe02
p2_total = p1_total + t_fe03
p1_sp = int(math.ceil(p1_total * 1.25))
p2_sp = int(math.ceil(p2_total * 1.25))

now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
lines = [
    "# Manifest des bundles Repomix — Audit Frontend Paper Trading",
    "",
    f"- **Généré le** : `{now_utc}`",
    f"- **Outil** : Repomix `{repomix_version}` / Node `{node_version}` (`style: xml`, `showLineNumbers: true`, `encoding: o200k_base`, `security.enableSecurityCheck: true`)",
    "- **Périmètre** : uniquement Paper Trading UI (`backtest_engine/live/paper_trading/static/`), son contrat API/sécurité/DB v7 et ses tests/docs dédiés (sans UI Backtest `web_static/`/`web.py`).",
    "- **Exclusions notables (anti-biais & poids)** : `memory-bank/`, `.agents/`, `docs/audit/`, `**/vendor/` (Lightweight Charts v4.1.3 documenté dans les instructions), `*.min.js`, `favicon.ico`, `.env`, `*.log`, `*.db`, `storage/`.",
    "- **Contrats compressés (Tree-sitter)** : `order_execution.py` et `engine.py` dans `fe_02` (signatures uniquement).",
    "",
    "## Inventaire des bundles",
    "",
    "| Bundle | Fichiers | Complets | Compressés | Taille (Ko) | Tokens (`o200k_base`) | Budget | % Budget | Statut |",
    "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
]

for r in rows:
    tok_s = f"{r['tokens']:,}".replace(",", " ") if r["tokens"] is not None else "n/a"
    bud_s = f"{r['budget']:,}".replace(",", " ") if r["budget"] else "n/a"
    lines.append(
        f"| `{r['bundle']}` | {r['files']} | {r['full']} | {r['compressed']} | {r['size_kb']:.1f} | {tok_s} | {bud_s} | {r['pct']} | {r['status']} |"
    )

tot_s = f"{total_tokens_all:,}".replace(",", " ")
lines.extend([
    "",
    f"**Total cumulé** : `{tot_s}` tokens `o200k_base` (marge SentencePiece Gemini +25 % : `{fmt_k(int(math.ceil(total_tokens_all * 1.25)))}`).",
    "",
    "## Workflow recommandé pour Gemini Web",
    "",
    "| Passe | Bundles à joindre | Tokens (`o200k_base`) | Estimation Gemini (+25 %) | Objectif |",
    "| :--- | :--- | ---: | ---: | :--- |",
    f"| **Passe 1 (audit sans biais)** | `fe_01` + `fe_02` | {p1_total:,} | {fmt_k(p1_sp)} | Audit complet UI ↔ API/Auth/CSRF/SSE/DB v7/Kill Switch |".replace(",", " "),
    f"| **Passe 2 (tests & docs)** | + `fe_03` (total `fe_01`–`fe_03`) | {p2_total:,} | {fmt_k(p2_sp)} | Trous de couverture (incl. remédiations P0/P1/P2) et dérive doc |".replace(",", " "),
    "",
    "### Prompt de démarrage prêt à copier-coller (Passe 1)",
    "",
    "```text",
    "Réalise un audit technique indépendant et approfondi du frontend Paper Trading en suivant les instructions embarquées dans les bundles XML joints (fe_01_paper_frontend_ui.xml et fe_02_paper_api_and_security_contract.xml).",
    "Vérifie en priorité : sécurité client/transport (XSS/sinks DOM/SVG, CSRF, sessions HMAC v2 jti, redirections login, headers CSP/CORS/cookies), alignement exact des 18 routes API ↔ UI, flux SSE /api/logs/stream et courses asynchrones, précision financière Decimal ↔ JS et fuseaux TIMESTAMPTZ/DST/market_hours, usage de TradingView Lightweight Charts v4.1.3, accessibilité et CSS responsive.",
    "Ne signale aucune remarque cosmétique ni corps manquant sur les fichiers compressés Tree-sitter (order_execution.py, engine.py). Cite systématiquement chemin/fichier:Lx-Ly et restitue les constats dans le tableau Markdown demandé.",
    "```",
    "",
    "### Prompt de relance (Passe 2, après ajout de `fe_03`)",
    "",
    "```text",
    "Je joins maintenant fe_03_paper_frontend_tests_and_docs.xml (tests UI/API/sécurité/remédiations P0-P1-P2 et docs live). À partir de tes constats de Passe 1, identifie : (1) quels défauts ne sont couverts par aucun test, (2) les scénarios frontend critiques sans couverture automatisée (JS/DOM/SSE/CSRF/erreurs réseau/états dégradés), et (3) les écarts entre la documentation live et le code réel UI/API.",
    "```",
    "",
    "## Contrôles qualité automatiques",
    "",
    f"- **Fichiers interdits ou hors périmètre détectés** : `{len(forbidden_hits)}`",
    f"- **Dépassements de `tokenBudget`** : `{len(budget_failures)}`",
    f"- **Exclus automatiquement par `secretlint`** : `{len(security_excluded)}`",
    f"- **Fichiers UI Paper Trading manquants dans `fe_01`** : `{len(missing_ui)}` / `{len(ui_expected)}` attendus",
    f"- **Fichiers explicites manquants (`fe_02`/`fe_03`)** : `{len(missing_configured)}`",
    f"- **Doublons inattendus en mode intégral** : `{len(dup_full)}`",
])

if security_excluded:
    lines.append("")
    lines.append("### FICHIERS EXCLUS PAR `secretlint` (ACTION MANUELLE RECOMMANDÉE)")
    for b, rel in security_excluded:
        lines.append(f"- `{b}` : `{rel}` (secret détecté et bloqué avant export)")

if forbidden_hits:
    lines.append("")
    lines.append("### ALERTES FICHIERS INTERDITS")
    for b, rel in forbidden_hits:
        lines.append(f"- `{b}` : `{rel}`")

if missing_ui:
    lines.append("")
    lines.append("### FICHIERS UI MANQUANTS DANS `fe_01`")
    for f in missing_ui:
        lines.append(f"- `{f}`")

if missing_configured:
    lines.append("")
    lines.append("### FICHIERS EXPLICITES MANQUANTS")
    for b, f in missing_configured:
        lines.append(f"- `{b}` : `{f}`")

if dup_full:
    lines.append("")
    lines.append("### DOUBLONS INATTENDUS EN MODE INTÉGRAL")
    for f, locs in dup_full:
        lines.append(f"- `{f}` : `{', '.join(locs)}`")

manifest_path = output_dir / "MANIFEST.md"
manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

print("=== VERIFICATION GLOBALE (FRONTEND PAPER TRADING) ===")
print(f"Manifest ecrit: {manifest_path}")
print(f"Tokens cumules (o200k_base): {total_tokens_all:,}")
print(f"Fichiers interdits: {len(forbidden_hits)}")
print(f"Depassements tokenBudget: {len(budget_failures)}")
print(f"Exclus par secretlint: {len(security_excluded)}")
print(f"UI manquants (fe_01): {len(missing_ui)}/{len(ui_expected)}")
print(f"Explicites manquants: {len(missing_configured)}")
print(f"Doublons inattendus: {len(dup_full)}")

if forbidden_hits or budget_failures or missing_ui or missing_configured or dup_full:
    if forbidden_hits:
        print("INTERDITS:", forbidden_hits, file=sys.stderr)
    if budget_failures:
        print("BUDGETS:", budget_failures, file=sys.stderr)
    if missing_ui:
        print("UI MANQUANTS:", missing_ui, file=sys.stderr)
    if missing_configured:
        print("EXPLICITES MANQUANTS:", missing_configured, file=sys.stderr)
    if dup_full:
        print("DOUBLONS:", dup_full, file=sys.stderr)
    sys.exit(1)
PY
