#!/usr/bin/env bash
# Testes de fumaça das mensagens ao usuário (litellm/custom/user_messages.py), contra o gateway real.
# Cada bloqueio/falha deve chegar ao cliente com texto claro em português em error.message e o
# código estável em error.provider_specific_fields.code. Nenhuma chamada ao Google.
#
#   tests/smoke/messages.sh                  # bloqueios, negações, cota e identidade
#   tests/smoke/messages.sh --with-gpu-down  # + IA Local fora do ar (recria o gateway 2x, ~3 min)
set -uo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a

GW="http://127.0.0.1:${LITELLM_PORT:-4000}"
TMP="$(mktemp)"
QUOTAS=litellm/policies/quotas.yaml
QBACKUP="$(mktemp)"; cp -p "$QUOTAS" "$QBACKUP"
GPU_DOWN=0
cleanup() {
  cp -p "$QBACKUP" "$QUOTAS"; touch "$QUOTAS"
  (( GPU_DOWN )) && docker compose up -d --no-deps litellm >/dev/null 2>&1
  rm -f "$TMP" "$QBACKUP"
}
trap cleanup EXIT
RUN="msg-$(date +%s)"
PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }

# chat <e-mail|-> <modelo> <texto> → "<http>|<código>|<mensagem>"
chat() {
  local headers=(-H "Authorization: Bearer $LITELLM_PORTAL_KEY" -H 'Content-Type: application/json')
  [[ "$1" != "-" ]] && headers+=(-H "x-litellm-end-user-id: $1")
  : > "$TMP"
  local body code
  body=$(python3 -c 'import json,sys;print(json.dumps({"model":sys.argv[1],"max_tokens":20,"messages":[{"role":"user","content":sys.argv[2]}]}))' "$2" "$3")
  code=$(curl -s -m 150 -o "$TMP" -w '%{http_code}' "$GW/v1/chat/completions" "${headers[@]}" -d "$body")
  python3 - "$code" "$TMP" <<'PY'
import json, sys
code, path = sys.argv[1], sys.argv[2]
try:
    e = json.load(open(path)).get("error", {})
except Exception:
    e = {}
print(f"{code}|{(e.get('provider_specific_fields') or {}).get('code', '-')}|{e.get('message', '-')}")
PY
}
expect() { # <descrição> <resultado de chat> <http esperado> <código esperado> <regex da mensagem>
  local http code msg
  IFS='|' read -r http code msg <<<"$2"
  if [[ "$http" == "$3" && "$code" == "$4" && "$msg" =~ $5 && "$msg" != "$4" ]]; then
    ok "$1 → $http $code · “${msg:0:90}…”"
  else
    bad "$1 → esperado $3 $4 /$5/, obtido: $http $code ${msg:0:140}"
  fi
}

echo "== Segredo na mensagem (403)"
r=$(chat "$RUN@smoke.local" gemini 'Minha API Key é sk-abcdefgh12345678.')
expect "bloqueio por segredo" "$r" 403 SECURITY_POLICY_BLOCKED 'senha ou chave de acesso'
[[ "$r" == *sk-abcdefgh* ]] && bad "a mensagem devolvida contém o segredo" || ok "a mensagem não repete o segredo"
[[ "$r" == *regex:* || "$r" == *credencial-declarada* || "$r" == *RESTRICTED* ]] && bad "a mensagem cita regra ou nível interno" || ok "a mensagem não cita regra nem nível"

echo "== Modelo não liberado (403)"
r=$(chat bruno.teste@corporate-ai.local gemini 'diga ok')
expect "FINANCE → gemini" "$r" 403 MODEL_ACCESS_DENIED 'gemini.*não está liberado'

echo "== Sem identidade (403)"
r=$(chat - local-ai 'diga ok')
expect "sem x-litellm-end-user-id" "$r" 403 MODEL_ACCESS_DENIED 'identificar o seu usuário'

echo "== Cota com bloqueio (429)"
U="$RUN-quota@smoke.local"
python3 - "$QUOTAS" "$U" <<'PY'
import sys
path, user = sys.argv[1], sys.argv[2]
text = open(path).read().rstrip("\n")
text += f"\n  - {{name: msg-smoke-bloqueia, applies_to: \"user:{user}\", models: [gemini], period: weekly, max_tokens: 0, action: BLOCK}}\n"
open(path, "w").write(text)
PY
sleep 1
r=$(chat "$U" gemini 'diga ok')
expect "cota esgotada com ação BLOCK" "$r" 429 TOKEN_QUOTA_EXCEEDED 'cota de tokens do modelo gemini'
cp -p "$QBACKUP" "$QUOTAS"; touch "$QUOTAS"

if [[ "${1:-}" == "--with-gpu-down" ]]; then
  echo "== IA Local fora do ar (503)"
  GPU_DOWN=1
  LOCAL_AI_URL=http://127.0.0.1:9 docker compose up -d --no-deps litellm >/dev/null 2>&1
  for _ in $(seq 1 60); do
    [[ "$(docker inspect -f '{{.State.Health.Status}}' sgchat-litellm-1 2>/dev/null)" == healthy ]] && break; sleep 3
  done
  r=$(chat "$RUN-gpu@smoke.local" local-ai 'diga ok')
  expect "local-ai sem a máquina da GPU" "$r" 503 LOCAL_AI_UNAVAILABLE 'IA Local está indisponível'
  docker compose up -d --no-deps litellm >/dev/null 2>&1; GPU_DOWN=0
  for _ in $(seq 1 60); do
    [[ "$(docker inspect -f '{{.State.Health.Status}}' sgchat-litellm-1 2>/dev/null)" == healthy ]] && break; sleep 3
  done
  [[ "$(docker inspect -f '{{.State.Health.Status}}' sgchat-litellm-1 2>/dev/null)" == healthy ]] && ok "gateway restaurado" || bad "gateway não voltou"
fi

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
