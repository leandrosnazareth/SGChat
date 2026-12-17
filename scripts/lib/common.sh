#!/usr/bin/env bash
# Funções e variáveis comuns dos scripts (usar com `. scripts/lib/common.sh`, na raiz do repositório).
#
# - carrega o .env;
# - define as URLs HTTPS dos portais (Caddy, no IP do servidor) e o arquivo da CA interna,
#   para curl/Python verificarem o certificado em vez de desligar a verificação;
# - sg_admin_log: registra ações administrativas (sem segredos) em logs/admin-actions.log.

[[ -f .env ]] || { echo "common: .env não encontrado (rode scripts/init-env.sh)" >&2; return 2 2>/dev/null || exit 2; }
set -a; . ./.env; set +a

: "${SERVER_HOST:?defina SERVER_HOST (IP do servidor) no .env}"
export CHAT_URL="https://${SERVER_HOST}:${LIBRECHAT_PORT:-3080}"
export LANGFUSE_URL="https://${SERVER_HOST}:${LANGFUSE_PORT:-3000}"
export AUDIT_URL="https://${SERVER_HOST}:${AUDIT_PORTAL_PORT:-3090}"
export USAGE_URL="https://${SERVER_HOST}:${USAGE_PORTAL_PORT:-3095}"
export GATEWAY_URL="http://127.0.0.1:${LITELLM_PORT:-4000}"
export SGCHAT_CA_FILE="${SGCHAT_CA_FILE:-$PWD/sgchat-root-ca.crt}"

# Garante o certificado raiz da CA interna do Caddy (exporta se ainda não existir).
sg_ensure_ca() {
  [[ -s "$SGCHAT_CA_FILE" ]] && return 0
  scripts/export-ca.sh --quiet || return 1
}

# curl com a CA interna: sg_curl -s "$CHAT_URL/health"
sg_curl() {
  sg_ensure_ca || return 1
  curl --cacert "$SGCHAT_CA_FILE" "$@"
}

# Registro de ações administrativas: data, usuário do SO e ação. Nunca grave senhas aqui.
sg_admin_log() {
  mkdir -p logs
  printf '%s %s@%s %s\n' "$(date -u +%FT%TZ)" "${USER:-?}" "$(hostname)" "$*" >> logs/admin-actions.log
}
