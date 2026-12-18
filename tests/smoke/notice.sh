#!/usr/bin/env bash
# Testes de fumaça do aviso de redirecionamento (litellm/custom/user_messages.py), contra o gateway
# real. Quando a política troca o modelo externo escolhido pela IA Local (conteúdo não público ou cota
# esgotada), a resposta começa com um aviso — com e sem streaming. Nenhuma chamada ao Google: os
# redirecionamentos acontecem ANTES do provedor.
# Nota: o LiteLLM registra no Langfuse o texto efetivamente entregue ao cliente; portanto o trace de uma
# resposta redirecionada contém o aviso. Os metadados da decisão (requested/effective_model...) continuam.
# Uso: tests/smoke/notice.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a

GW="http://127.0.0.1:${LITELLM_PORT:-4000}"
TMP="$(mktemp)"
QUOTAS=litellm/policies/quotas.yaml
QBACKUP="$(mktemp)"; cp -p "$QUOTAS" "$QBACKUP"
trap 'cp -p "$QBACKUP" "$QUOTAS"; touch "$QUOTAS"; rm -f "$TMP" "$QBACKUP"' EXIT
RUN="ntc-$(date +%s)"
ANA=ana.teste@corporate-ai.local            # DEVELOPER: pode usar o gemini
PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }

# reply <e-mail> <modelo> <texto> <stream: 0|1> → "<http>|<texto da resposta>"
reply() {
  local body code
  body=$(python3 -c 'import json,sys;print(json.dumps({"model":sys.argv[1],"max_tokens":30,"stream":sys.argv[3]=="1","messages":[{"role":"user","content":sys.argv[2]}]}))' "$2" "$3" "$4")
  : > "$TMP"
  code=$(curl -s -m 150 -o "$TMP" -w '%{http_code}' "$GW/v1/chat/completions" \
    -H "Authorization: Bearer $LITELLM_PORTAL_KEY" -H 'Content-Type: application/json' -H "x-litellm-end-user-id: $1" -d "$body")
  python3 - "$code" "$TMP" "$4" <<'PY'
import json, sys
code, path, stream = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
raw = open(path, encoding="utf-8").read()
text = ""
try:
    if stream:
        for line in raw.splitlines():
            if line.startswith("data: ") and line[6:].strip() != "[DONE]":
                for ch in json.loads(line[6:]).get("choices", []):
                    text += (ch.get("delta") or {}).get("content") or ""
    else:
        text = json.loads(raw)["choices"][0]["message"]["content"] or ""
except Exception:
    text = ""
print(f"{code}|{text.replace(chr(10), ' ')}")
PY
}
NOTICE_SEC='ℹ️ Esta resposta foi gerada pela IA Local, e não pelo modelo gemini'
CONFIDENTIAL='Analise o contrato confidencial do cliente XPTO e liste os riscos.'

echo "== Conteúdo não público com gemini escolhido → IA Local + aviso"
r=$(reply "$ANA" gemini "$CONFIDENTIAL ($RUN)" 0)
[[ "${r%%|*}" == 200 && "${r#*|}" == "$NOTICE_SEC"* ]] && ok "sem streaming: a resposta começa com o aviso" || bad "sem streaming: ${r:0:200}"
r=$(reply "$ANA" gemini "$CONFIDENTIAL ($RUN-s)" 1)
[[ "${r%%|*}" == 200 && "${r#*|}" == "$NOTICE_SEC"* ]] && ok "com streaming: a resposta começa com o aviso" || bad "com streaming: ${r:0:200}"
n=$(grep -o 'ℹ️' <<<"${r#*|}" | wc -l)
[[ "$n" == 1 ]] && ok "o aviso aparece uma única vez" || bad "o aviso apareceu $n vez(es)"

echo "== Sem redirecionamento → sem aviso"
r=$(reply "$ANA" local-ai "Responda apenas: ok ($RUN)" 0)
[[ "${r%%|*}" == 200 && "${r#*|}" != ℹ️* ]] && ok "local-ai pedido e atendido: sem aviso" || bad "local-ai: ${r:0:160}"
r=$(reply "$ANA" auto "$CONFIDENTIAL ($RUN-a)" 0)
[[ "${r%%|*}" == 200 && "${r#*|}" != ℹ️* ]] && ok "auto (o gateway escolhe): sem aviso" || bad "auto: ${r:0:160}"

echo "== Cota esgotada com fallback → IA Local + aviso de cota"
U="$RUN-cota@smoke.local"
python3 - "$QUOTAS" "$U" <<'PY'
import sys
path, user = sys.argv[1], sys.argv[2]
text = open(path).read().rstrip("\n")
text += f"\n  - {{name: ntc-smoke-zero, applies_to: \"user:{user}\", models: [gemini], period: weekly, max_tokens: 0, action: LOCAL_FALLBACK}}\n"
open(path, "w").write(text)
PY
sleep 1
r=$(reply "$U" gemini 'Responda apenas: ok' 0)
[[ "${r%%|*}" == 200 && "${r#*|}" == *"cota de tokens do modelo gemini"* ]] && ok "aviso de cota de tokens" || bad "cota: ${r:0:200}"
cp -p "$QBACKUP" "$QUOTAS"; touch "$QUOTAS"

echo "== Decisão registrada (metadados) continua intacta"
row=""
for _ in $(seq 1 25); do
  row=$(docker compose exec -T postgres psql -U postgres -d litellm -tA -c "
    select model_group||'|'||coalesce(m->>'requested_model','')||'|'||coalesce(m->>'routing_reason','')
    from (select model_group, metadata::jsonb->'spend_logs_metadata' m, \"startTime\" from \"LiteLLM_SpendLogs\"
          where end_user='$ANA' and status='success' and (metadata::jsonb->'spend_logs_metadata'->>'routing_reason')='SECURITY_POLICY') s
    order by \"startTime\" desc limit 1" | tr -d '\r')
  [[ -n "$row" ]] && break; sleep 2
done
[[ "$row" == "local-ai|gemini|SECURITY_POLICY" ]] && ok "registro de uso: local-ai | gemini | SECURITY_POLICY" || bad "registro: $row"

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
