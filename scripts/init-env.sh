#!/usr/bin/env bash
# Cria ou completa o .env a partir do .env.example.
# - Variáveis já presentes no .env nunca são alteradas.
# - Variáveis ausentes são adicionadas; as marcadas [secret] recebem valor aleatório.
set -euo pipefail

cd "$(dirname "$0")/.."
EXAMPLE=.env.example
ENV_FILE=.env

umask 077
touch "$ENV_FILE"

secret_for() {
  case "$1" in
    LITELLM_MASTER_KEY|LITELLM_PORTAL_KEY) echo "sk-$(openssl rand -hex 32)" ;;
    LANGFUSE_INIT_PROJECT_PUBLIC_KEY)      echo "pk-lf-$(openssl rand -hex 16)" ;;
    LANGFUSE_INIT_PROJECT_SECRET_KEY)      echo "sk-lf-$(openssl rand -hex 16)" ;;
    LIBRECHAT_CREDS_IV|LANGFUSE_INIT_USER_PASSWORD) openssl rand -hex 16 ;;
    *)                                     openssl rand -hex 32 ;;
  esac
}

added=0
while IFS= read -r line; do
  [[ "$line" =~ ^([A-Z_][A-Z0-9_]*)=([^#]*)(#.*)?$ ]] || continue
  name="${BASH_REMATCH[1]}"
  value="${BASH_REMATCH[2]}"
  value="${value%"${value##*[![:space:]]}"}"   # remove espaços finais, preserva aspas
  comment="${BASH_REMATCH[3]:-}"
  grep -qE "^${name}=" "$ENV_FILE" && continue
  if [[ "$comment" == *"[secret]"* && -z "$value" ]]; then
    value="$(secret_for "$name")"
  fi
  echo "${name}=${value}" >> "$ENV_FILE"
  added=$((added + 1))
done < "$EXAMPLE"

echo "init-env: ${added} variável(is) adicionada(s) a ${ENV_FILE}."

# SERVER_HOST (IP do servidor) entra no certificado TLS e nas URLs dos portais.
if grep -qE '^SERVER_HOST=$' "$ENV_FILE"; then
  detected="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  if [[ -n "$detected" ]]; then
    sed -i "s|^SERVER_HOST=\$|SERVER_HOST=${detected}|" "$ENV_FILE"
    echo "init-env: SERVER_HOST=${detected} (detectado; confira se é o IP que os usuários acessam)."
  else
    echo "init-env: AVISO — defina SERVER_HOST (IP do servidor) no .env; a stack não sobe sem ele."
  fi
fi
if grep -qE '^LOCAL_AI_URL=$' "$ENV_FILE"; then
  echo "init-env: AVISO — defina LOCAL_AI_URL (http://<IP da máquina da GPU>:11434) no .env; a stack não sobe sem ele (ver local-ai-host/README.md)."
fi
missing=$(grep -E '^GEMINI_API_KEY=$' "$ENV_FILE" || true)
[[ -n "$missing" ]] && echo "init-env: aviso — GEMINI_API_KEY vazia; o modelo 'gemini' não funcionará."
exit 0
