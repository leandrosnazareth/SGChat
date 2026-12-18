#!/usr/bin/env bash
# Cotas de tokens e de custo por usuário, grupo ou todos, por MODELO e período — sem editar o YAML à mão.
#
#   scripts/quotas.sh set <e-mail|group:NOME|all> <modelo|external> <daily|weekly|monthly> \
#                         [--tokens N] [--usd N] [--action BLOCK|LOCAL_FALLBACK] [--override]
#   scripts/quotas.sh show <e-mail>      # limites EFETIVOS por modelo, consumo real e o que resta
#   scripts/quotas.sh list               # todas as regras (gerenciadas por este script e manuais)
#   scripts/quotas.sh remove <regra>     # remove uma regra gerenciada (veja os nomes em `list`)
#
# Exemplo: o usuário X tem 100 tokens/mês no modelo ia-a e 200 no ia-b; a IA Local não tem limite:
#   scripts/quotas.sh set x@empresa.local ia-a monthly --tokens 100 --override
#   scripts/quotas.sh set x@empresa.local ia-b monthly --tokens 200 --override
#
# --override: a regra SUBSTITUI as regras mais gerais (grupo, todos) para o mesmo modelo e período; sem ele
# ela se SOMA às demais e vale a mais restritiva (não dá para liberar mais que o padrão). A regra
# substituída some inteira (inclusive o limite em US$): repita --usd se quiser mantê-lo.
# Ao esgotar: --action LOCAL_FALLBACK (padrão do .env) responde pela IA Local; BLOCK recusa (HTTP 429).
# A IA Local (modelos de unlimited_models) não aceita cota. A regra global da empresa e as regras
# especiais continuam sendo editadas à mão em litellm/policies/quotas.yaml.
#
# As regras criadas aqui ficam num bloco marcado no fim de quotas.yaml; o resto do arquivo não é tocado.
# Toda mudança passa por scripts/policy-apply.sh (valida, guarda a versão anterior e vale na próxima
# requisição) e é registrada em logs/admin-actions.log.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/admin-log.sh

POLICY=litellm/policies/quotas.yaml
die() { echo "quotas: $*" >&2; exit 1; }
usage() { sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
policyctl() { docker compose run --rm --no-deps -T --entrypoint python3 litellm /app/tools/policyctl.py "$@"; }

apply_edit() { # <rótulo do log> <args do policyctl...>
  local label="$1"; shift
  local tmp; tmp="$(mktemp)"
  if ! policyctl "$@" < "$POLICY" > "$tmp"; then rm -f "$tmp"; die "nada foi alterado"; fi
  scripts/policy-apply.sh quotas "$tmp" || { rm -f "$tmp"; die "a mudança NÃO foi aplicada"; }
  rm -f "$tmp"
  sg_admin_log "quotas $label"
}

(( $# )) || usage
command="$1"; shift
case "$command" in
  list) policyctl quotas-list < "$POLICY" ;;
  show)
    [[ -n "${1:-}" ]] || usage
    policyctl quotas-show --user "$1" ;;
  set)
    [[ $# -ge 3 ]] || usage
    target="$1"; model="$2"; period="$3"; shift 3
    apply_edit "set $target $model $period $*" quotas-set "$target" "$model" "$period" "$@" ;;
  remove)
    [[ -n "${1:-}" ]] || usage
    apply_edit "remove $1" quotas-remove "$1" ;;
  -h|--help) usage ;;
  *) usage ;;
esac
