#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR="${REPO_ROOT}/configs/repomix"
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

mkdir -p "${OUTPUT_DIR}"

shopt -s nullglob
ALL_CONFIGS=("${CONFIG_DIR}"/[0-9][0-9]_*.json)
shopt -u nullglob

SELECTED_CONFIGS=()
if [[ "$#" -eq 0 ]]; then
  SELECTED_CONFIGS=("${ALL_CONFIGS[@]}")
else
  for arg in "$@"; do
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

echo "Node: $("${NODE_EXEC}" -v) (${NODE_EXEC})"
echo "Repomix: $("${NODE_EXEC}" "${REPOMIX_BIN}" --version) (${REPOMIX_BIN})"
echo "Generation de ${#SELECTED_CONFIGS[@]} bundle(s) dans ${OUTPUT_DIR}..."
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

"${PYTHON_BIN}" - "${REPO_ROOT}" "${CONFIG_DIR}" "${OUTPUT_DIR}" "${LOG_DIR}" <<'PY'
import fnmatch
import json
import os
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

configs = sorted(config_dir.glob("[0-9][0-9]_*.json"))

file_tag_re = re.compile(r'<file path="([^"]+)">')
tokens_re = re.compile(r"Total Tokens:\s*([\d,.\s]+)\s*tokens")
files_re = re.compile(r"Total Files:\s*([\d,.\s]+)\s*files")

forbidden_exact = {
    ".env",
    "trading_audit.log",
    "docs/trading212/API/api.json",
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
)
forbidden_suffixes = (".log", ".db", ".sqlite", ".parquet", ".ico", ".png", ".xlsx", ".min.js")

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
full_locations = defaultdict(list)
compressed_locations = defaultdict(list)
forbidden_hits = []
total_tokens_all = 0
budget_failures = []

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
    # Remove trailing directory summary duplicate if any; tags are exact per packed file
    n_full = 0
    n_comp = 0
    for rel in paths_in_xml:
        if is_forbidden(rel):
            forbidden_hits.append((base, rel))
        if is_compressed(rel, patterns):
            n_comp += 1
            compressed_locations[rel].append(base)
        else:
            n_full += 1
            full_locations[rel].append(base)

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
        if budget and tokens > budget:
            budget_failures.append((base, tokens, budget))
        pct = f"{(tokens / budget * 100):.1f}%" if budget else "n/a"
        status = "PASS" if (not budget or tokens <= budget) else "FAIL"
    else:
        pct = "n/a"
        status = "WARN"

    rows.append({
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

# Completeness check across core tracked files (only meaningful when all 8 bundles exist)
all_present = len(rows) == len(configs)
intentional_shared_full = {"configs/market_hours.json"}
security_excluded = []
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
tracked = subprocess.check_output(["git", "ls-files"], cwd=repo_root).decode().splitlines()
required_core = []
gitignored_scratch = []
for f in tracked:
    if f in ("scripts/build_audit_bundles.sh",):
        continue
    if f.startswith("scripts/scratch_"):
        gitignored_scratch.append(f)
        continue
    if f.endswith((".ico", ".png", ".jpg", ".xlsx", ".parquet", ".db", ".sqlite", ".csv")):
        continue
    if "/vendor/" in f or f.endswith(".min.js"):
        continue
    if (
        f.startswith(("backtest_engine/", "pine_scripts_convert_to_python/", "scripts/", "tests/", "Google_Apps_Script/", ".github/", "configs/"))
        and not f.startswith("configs/repomix/")
    ) or f in (
        "run_ingestor.py",
        "run_paper_trader.py",
        "start_backtest_engine.sh",
        "Dockerfile",
        ".dockerignore",
        ".env.template",
        ".gitignore",
        "requirements-base.txt",
        "requirements-backtest.txt",
        "requirements-live.txt",
        "README.md",
        "AGENTS.md",
        "docs/backtester/architecture.md",
    ):
        required_core.append(f)

missing_full = (
    sorted(f for f in required_core if f not in full_locations and f not in security_excluded_paths)
    if all_present
    else []
)
dup_full = sorted(
    (f, locs) for f, locs in full_locations.items() if len(locs) > 1 and f not in intentional_shared_full
)

now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
lines = [
    "# Manifest des bundles Repomix (`trading_automation_v2`)",
    "",
    f"- **Généré le** : `{now_utc}`",
    "- **Outil** : Repomix `1.20.0` (`style: xml`, `showLineNumbers: true`, `encoding: o200k_base`, `security.enableSecurityCheck: true`)",
    "- **Exclusions notables** : `memory-bank/`, `.agents/`, `docs/trading212/API/api.json`, `docs/audit/`, `docs/beyasian/`, `docs/recherches/`, `pine_scripts/` bruts, `**/vendor/`, `.env`, `*.log`, `*.db`, `storage/`.",
    "- **Inclusion confirmée** : `pine_scripts_convert_to_python/` inclus intégralement dans `03_strategies_and_indicators.xml` (importé à l'exécution par 14 stratégies et copié dans `Dockerfile:30`).",
    "- **Partage intentionnel** : `configs/market_hours.json` présent en mode intégral dans `00` et `01` (utile pour auditer `01` seul).",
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
    f"**Total cumulé (avec contrats compressés inter-bundles)** : `{tot_s}` tokens `o200k_base` (note : Gemini utilise SentencePiece ; garder une marge de 20–30 %).",
    "",
    "## Combinaisons recommandées pour Gemini (fenêtre 1 M tokens)",
    "",
    "| Type d'audit | Bundles à charger | Tokens cumulés (`o200k_base`) |",
    "| :--- | :--- | ---: |",
    "| Live / Paper Trading & Sécurité | `00` + `01` | ~226 K |",
    "| Live Full-Stack + Tests | `00` + `01` + `04` + `05` | ~466 K |",
    "| Backtest Core, Mémoire & Optuna | `00` + `02` + `06` | ~375 K |",
    "| Stratégies, Indicateurs & Parité Pine | `00` + `03` | ~347 K |",
    "| Frontends (Paper Trading + Backtest UI) | `00` + `04` | ~200 K |",
    "| Pipeline Data & Exploitation | `00` + `07` | ~212 K |",
    "",
    "## Contrôles qualité automatiques",
    "",
    f"- **Fichiers interdits détectés** : `{len(forbidden_hits)}`",
    f"- **Dépassements de `tokenBudget`** : `{len(budget_failures)}`",
    f"- **Exclus automatiquement par `secretlint`** : `{len(security_excluded)}`",
    f"- **Scripts `scratch_*.py` ignorés via `.gitignore`** : `{len(gitignored_scratch)}`",
    f"- **Couverture complète (`00`–`07`)** : `{'Vérifiée' if all_present else 'Partielle (tous les bundles non présents)'}` — manquants inattendus : `{len(missing_full)}`",
    f"- **Doublons inattendus en mode intégral** : `{len(dup_full)}`",
])

if security_excluded:
    lines.append("")
    lines.append("### FICHIERS EXCLUS PAR `secretlint` (ACTION MANUELLE RECOMMANDÉE)")
    for b, rel in security_excluded:
        lines.append(f"- `{b}` : `{rel}` (secret détecté et bloqué avant export)")

if gitignored_scratch:
    lines.append("")
    lines.append("### SCRIPTS `scratch_*.py` IGNORÉS (`.gitignore`)")
    for f in sorted(gitignored_scratch):
        lines.append(f"- `{f}`")

if forbidden_hits:
    lines.append("")
    lines.append("### ALERTES FICHIERS INTERDITS")
    for b, rel in forbidden_hits:
        lines.append(f"- `{b}` : `{rel}`")

if missing_full:
    lines.append("")
    lines.append("### FICHIERS MANQUANTS EN MODE INTÉGRAL")
    for f in missing_full:
        lines.append(f"- `{f}`")

if dup_full:
    lines.append("")
    lines.append("### DOUBLONS INATTENDUS EN MODE INTÉGRAL")
    for f, locs in dup_full:
        lines.append(f"- `{f}` : `{', '.join(locs)}`")

manifest_path = output_dir / "MANIFEST.md"
manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

print("=== VERIFICATION GLOBALE ===")
print(f"Manifest ecrit: {manifest_path}")
print(f"Tokens cumules (o200k_base): {total_tokens_all:,}")
print(f"Fichiers interdits: {len(forbidden_hits)}")
print(f"Depassements tokenBudget: {len(budget_failures)}")
print(f"Exclus par secretlint: {len(security_excluded)}")
print(f"Scripts scratch ignores: {len(gitignored_scratch)}")
print(f"Manquants inattendus: {len(missing_full)}")
print(f"Doublons inattendus: {len(dup_full)}")

if forbidden_hits or budget_failures or missing_full or dup_full:
    if forbidden_hits:
        print("INTERDITS:", forbidden_hits, file=sys.stderr)
    if budget_failures:
        print("BUDGETS:", budget_failures, file=sys.stderr)
    if missing_full:
        print("MANQUANTS:", missing_full, file=sys.stderr)
    if dup_full:
        print("DOUBLONS:", dup_full, file=sys.stderr)
    sys.exit(1)
PY
