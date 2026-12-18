#!/usr/bin/env bash
# Explica por que um usuário receberia determinada decisão do gateway: simula o pedido pela mesma
# cadeia de hooks (acesso → segurança → auto → cota) e mostra grupos, classificação, regras que
# dispararam, o modelo que atenderia (ou o bloqueio) e a mensagem que o usuário veria.
# Nada é enviado a modelos externos nem gravado (sem registro de uso, trace ou log do texto).
#
#   scripts/explain.sh --user E-MAIL --model MODELO --text "mensagem"
#   scripts/explain.sh --user E-MAIL --model auto --file mensagem.txt
#   echo "mensagem" | scripts/explain.sh --user E-MAIL --model gemini
#
# Opções:
#   --dir PASTA      usa as políticas de uma pasta candidata (veja a decisão ANTES de aplicar)
#   --semantic       consulta o classificador semântico (IA Local, na GPU); sem isso, ele não é consultado
#   --quota          usa o consumo REAL de cota (lê o banco do gateway); sem isso, o consumo é zero
#   --no-presidio    não consulta o Presidio
#   --show-match     mostra o trecho (mascarado) que acionou cada regra
#   --json           saída em JSON
#
# Dica: texto sensível fica no histórico do shell e na lista de processos se passado em --text;
# prefira --file ou a entrada padrão. Use só texto que VOCÊ digitou para testar (não conversas de usuários).
set -euo pipefail
cd "$(dirname "$0")/.."

[[ -f .env ]] || { echo "explain: .env não encontrado (rode scripts/init-env.sh)" >&2; exit 2; }
ARGS=(); MOUNTS=(); STDIN_FILE=""
while (( $# )); do
  case "$1" in
    --dir)
      [[ -d "${2:-}" ]] || { echo "explain: pasta não encontrada: ${2:-}" >&2; exit 2; }
      MOUNTS=(-v "$(cd "$2" && pwd -P):/candidate:ro"); ARGS+=(--dir /candidate); shift 2 ;;
    --file)
      [[ -f "${2:-}" ]] || { echo "explain: arquivo não encontrado: ${2:-}" >&2; exit 2; }
      STDIN_FILE="$2"; shift 2 ;;
    -h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done

run() {
  docker compose run --rm --no-deps -T --entrypoint python3 ${MOUNTS[@]+"${MOUNTS[@]}"} litellm \
    /app/tools/policyctl.py explain "${ARGS[@]}"
}
if [[ -n "$STDIN_FILE" ]]; then run < "$STDIN_FILE"; else run; fi
