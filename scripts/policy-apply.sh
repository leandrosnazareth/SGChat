#!/usr/bin/env bash
# Aplica uma política do gateway COM segurança: valida o conjunto com o arquivo novo no lugar do atual,
# guarda o atual em litellm/policies/.history/ e troca por renomeação atômica. A mudança vale na próxima
# requisição (sem reiniciar). Se a validação falhar, nada é alterado.
#
#   scripts/policy-apply.sh <política> <arquivo> [--strict] [--dry-run]
#   scripts/policy-apply.sh --history  <política>                    # versões guardadas
#   scripts/policy-apply.sh --rollback <política> [<arquivo do histórico>]   # volta à anterior (ou à indicada)
#
# <política>: model-access | security | quotas | routing | messages
# Registra a ação em logs/admin-actions.log. Código de saída: 0 ok · 1 recusada/erro · 2 uso.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/admin-log.sh

POLICY_DIR=litellm/policies
HIST="$POLICY_DIR/.history"
KEEP_HISTORY=50
NAMES=(model-access security quotas routing messages)

die()  { echo "policy-apply: $*" >&2; exit 1; }
usage(){ sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
valid_name() { local n; for n in "${NAMES[@]}"; do [[ "$n" == "$1" ]] && return 0; done; return 1; }

history_of() { ls -1 "$HIST/$1".*.yaml 2>/dev/null | sort || true; }   # AAAAMMDDTHHMMSSZ ordena cronologicamente

apply() { # <política> <arquivo candidato> <strict|""> <dry-run|""> <rótulo para o log>
  local name="$1" cand="$2" strict="$3" dry="$4" label="$5" tmp
  [[ -f "$cand" ]] || die "arquivo não encontrado: $cand"
  tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' RETURN
  cp "$POLICY_DIR"/*.yaml "$tmp"/
  cp "$cand" "$tmp/$name.yaml"
  echo "Validando o conjunto com $cand no lugar de $name.yaml..."
  if ! scripts/validate-policies.sh --dir "$tmp" ${strict:+--strict}; then
    die "NÃO aplicado: a validação falhou. $name.yaml continua como estava."
  fi
  if [[ -f "$POLICY_DIR/$name.yaml" ]] && cmp -s "$cand" "$POLICY_DIR/$name.yaml"; then
    echo "O arquivo é idêntico ao atual: nada a aplicar."; return 0
  fi
  if [[ -f "$POLICY_DIR/$name.yaml" ]]; then
    echo "--- diferenças (atual → novo):"; diff -u "$POLICY_DIR/$name.yaml" "$cand" | tail -n +3 | head -60 || true
  fi
  [[ -n "$dry" ]] && { echo "(--dry-run: nada foi alterado)"; return 0; }

  mkdir -p "$HIST"
  if [[ -f "$POLICY_DIR/$name.yaml" ]]; then
    cp -p "$POLICY_DIR/$name.yaml" "$HIST/$name.$(date -u +%Y%m%dT%H%M%SZ).yaml"
  fi
  cp "$cand" "$POLICY_DIR/.$name.yaml.new"                 # mesma pasta → o mv é atômico
  mv -f "$POLICY_DIR/.$name.yaml.new" "$POLICY_DIR/$name.yaml"
  history_of "$name" | head -n -"$KEEP_HISTORY" | xargs -r rm -f --   # poda o histórico antigo
  sg_admin_log "policy-apply $name $label"
  echo "Aplicado: $POLICY_DIR/$name.yaml (vale na próxima requisição). Para desfazer: scripts/policy-apply.sh --rollback $name"
}

(( $# )) || usage
case "$1" in
  -h|--help) usage ;;
  --history)
    valid_name "${2:-}" || usage
    history_of "$2" | sed 's|.*/||' ;;
  --rollback)
    name="${2:-}"; valid_name "$name" || usage
    target="${3:-}"
    if [[ -z "$target" ]]; then
      target="$(history_of "$name" | tail -n 1)"
      [[ -n "$target" ]] || die "sem histórico de $name"
    else
      [[ -f "$target" ]] || target="$HIST/$target"
    fi
    echo "Voltando $name.yaml para $(basename "$target")"
    apply "$name" "$target" "" "" "rollback para $(basename "$target")" ;;
  *)
    name="$1"; cand="${2:-}"; valid_name "$name" && [[ -n "$cand" ]] || usage
    shift 2
    strict=""; dry=""
    for arg in "$@"; do
      case "$arg" in --strict) strict=1 ;; --dry-run) dry=1 ;; *) usage ;; esac
    done
    apply "$name" "$cand" "$strict" "$dry" "de $cand" ;;
esac
