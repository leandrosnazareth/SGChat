#!/usr/bin/env bash
# Valida as políticas do gateway (litellm/policies/*.yaml): sintaxe, estrutura (com os MESMOS parsers dos
# hooks), referências entre arquivos (modelos, grupos, papéis de auditoria) e se os textos de
# messages.yaml são seguros para o histórico das conversas.
#
#   scripts/validate-policies.sh                  # as políticas em uso (litellm/policies)
#   scripts/validate-policies.sh --dir PASTA      # um conjunto candidato (precisa ter todos os arquivos)
#   scripts/validate-policies.sh --strict         # avisos também falham
#
# Por que existe: as políticas valem na próxima requisição, e um erro de sintaxe NEGA o acesso de todos
# (fail-closed). Valide antes de salvar. Para aplicar com validação, histórico e desfazer:
# scripts/policy-apply.sh. Código de saída: 0 ok · 1 erros (ou avisos com --strict) · 2 uso/ambiente.
set -euo pipefail
cd "$(dirname "$0")/.."

[[ -f .env ]] || { echo "validate-policies: .env não encontrado (rode scripts/init-env.sh)" >&2; exit 2; }
DIR=""; EXTRA=()
while (( $# )); do
  case "$1" in
    --dir) DIR="${2:?informe a pasta}"; shift 2 ;;
    --strict) EXTRA+=(--strict); shift ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "validate-policies: argumento desconhecido: $1" >&2; exit 2 ;;
  esac
done

MOUNTS=(); ARGS=()
if [[ -n "$DIR" ]]; then
  [[ -d "$DIR" ]] || { echo "validate-policies: pasta não encontrada: $DIR" >&2; exit 2; }
  MOUNTS=(-v "$(cd "$DIR" && pwd -P):/candidate:ro")
  ARGS=(--dir /candidate)
fi

# Container descartável do gateway (mesmos volumes e variáveis; não precisa da stack no ar).
exec docker compose run --rm --no-deps -T --entrypoint python3 ${MOUNTS[@]+"${MOUNTS[@]}"} litellm \
  /app/tools/policyctl.py validate ${ARGS[@]+"${ARGS[@]}"} ${EXTRA[@]+"${EXTRA[@]}"}
