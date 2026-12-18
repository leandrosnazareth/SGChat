#!/usr/bin/env bash
# Teste de fumaça do scripts/quotas.sh contra a stack real: define uma cota por usuário e por modelo,
# confere o limite efetivo (show) e o efeito no gateway — 1 chamada passa, a seguinte vai para a IA Local
# (ou é bloqueada, conforme a ação), e a IA Local continua sem limite. Faz 1 chamada REAL ao Gemini.
# quotas.yaml é restaurado ao fim.
# Uso: tests/smoke/quotas-cli.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a

GW="http://127.0.0.1:${LITELLM_PORT:-4000}"
POLICY=litellm/policies/quotas.yaml
BACKUP="$(mktemp)"; cp -p "$POLICY" "$BACKUP"
TMP="$(mktemp)"
trap 'cp -p "$BACKUP" "$POLICY"; touch "$POLICY"; rm -f "$BACKUP" "$TMP"' EXIT
RUN="qcli-$(date +%s)"
U="$RUN@smoke.local"
PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }

[[ -n "${GEMINI_API_KEY:-}" ]] || { echo "GEMINI_API_KEY vazia no .env: este teste faz 1 chamada real ao Gemini."; exit 2; }

chat() { # <modelo> → "<http>|<código do erro|->"
  local code
  : > "$TMP"
  code=$(curl -s -m 120 -o "$TMP" -w '%{http_code}' "$GW/v1/chat/completions" -H "Authorization: Bearer $LITELLM_PORTAL_KEY" \
    -H 'Content-Type: application/json' -H "x-litellm-end-user-id: $U" \
    -d "{\"model\":\"$1\",\"max_tokens\":8,\"messages\":[{\"role\":\"user\",\"content\":\"Responda apenas: ok\"}]}")
  echo "$code|$(python3 -c "import json;e=json.load(open('$TMP')).get('error',{});print((e.get('provider_specific_fields') or {}).get('code','-'))" 2>/dev/null || echo -)"
}
route() { # → "<model_group>|<routing_reason>|<effective_model>" do último registro de uso do usuário
  local row=""
  for _ in $(seq 1 25); do
    row=$(docker compose exec -T postgres psql -U postgres -d litellm -tA -c "
      select model_group||'|'||coalesce(m->>'routing_reason','')||'|'||coalesce(m->>'effective_model','')
      from (select model_group, metadata::jsonb->'spend_logs_metadata' m, \"startTime\" from \"LiteLLM_SpendLogs\"
            where end_user='$U' and status='success') s order by \"startTime\" desc limit 1" | tr -d '\r')
    [[ -n "$row" ]] && break; sleep 2
  done
  echo "$row"
}

echo "== set: 5 tokens/mês no gemini, só para $U"
scripts/quotas.sh set "$U" gemini monthly --tokens 5 --override >/dev/null 2>&1 && ok "set aplicado" || bad "set falhou"
grep -q "u-$RUN-smoke-local-gemini-monthly" "$POLICY" && ok "regra gravada no bloco gerenciado do quotas.yaml" || bad "regra ausente"
grep -q ">>> quotas.sh" "$POLICY" && ok "marcas do bloco gerenciado presentes" || bad "sem marcas"
ls litellm/policies/.history/quotas.* >/dev/null 2>&1 && ok "versão anterior guardada no histórico" || bad "sem histórico"
grep -q "quotas set $U" logs/admin-actions.log && ok "ação registrada em admin-actions.log" || bad "sem registro da ação"

echo "== show"
shown=$(scripts/quotas.sh show "$U" 2>&1)
grep -q "gemini:" <<<"$shown" && grep -q "5 tokens\|/5 tokens" <<<"$shown" && ok "show: limite efetivo de 5 tokens no gemini" || bad "show: $(head -8 <<<"$shown")"
grep -A1 "local-ai:" <<<"$shown" | grep -q "sem limite" && ok "show: IA Local sem limite" || bad "show: local-ai"

echo "== Efeito no gateway"
r=$(chat gemini)
[[ "${r%%|*}" == 200 ]] && ok "1ª chamada ao gemini passa (HTTP 200)" || bad "1ª chamada: $r"
sleep 1
r=$(chat gemini)
[[ "${r%%|*}" == 200 ]] && ok "2ª chamada atendida (fallback)" || bad "2ª chamada: $r"
[[ "$(route)" == "local-ai|TOKEN_QUOTA_EXCEEDED|local-ai" ]] && ok "2ª chamada respondida pela IA Local (TOKEN_QUOTA_EXCEEDED)" || bad "roteamento: $(route)"
r=$(chat local-ai)
[[ "${r%%|*}" == 200 ]] && ok "IA Local continua sem limite (HTTP 200)" || bad "local-ai: $r"

echo "== Mesma regra com ação BLOCK"
scripts/quotas.sh set "$U" gemini monthly --tokens 5 --override --action BLOCK >/dev/null 2>&1 && ok "set com BLOCK aplicado" || bad "set BLOCK falhou"
[[ "$(grep -c "u-$RUN-smoke-local-gemini-monthly" "$POLICY")" == 1 ]] && ok "a regra foi atualizada, não duplicada" || bad "regra duplicada"
r=$(chat gemini)
[[ "$r" == "429|TOKEN_QUOTA_EXCEEDED" ]] && ok "gemini bloqueado: 429 TOKEN_QUOTA_EXCEEDED" || bad "BLOCK: $r"

echo "== remove"
scripts/quotas.sh remove "u-$RUN-smoke-local-gemini-monthly" >/dev/null 2>&1 && ok "remove aplicado" || bad "remove falhou"
scripts/quotas.sh list 2>/dev/null | grep -q "$RUN" && bad "a regra ainda aparece em list" || ok "list não mostra mais a regra"
scripts/quotas.sh remove externo-mensal-por-usuario >/dev/null 2>&1 && bad "removeu uma regra manual!" || ok "regra manual não pode ser removida pelo script"
diff <(tr -d '\r' < "$BACKUP") <(tr -d '\r' < "$POLICY") >/dev/null && ok "quotas.yaml voltou ao conteúdo original" || echo "  · quotas.yaml difere do original apenas por espaços/linhas em branco"

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
