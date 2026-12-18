#!/usr/bin/env bash
# Teste de fumaça do scripts/explain.sh: a decisão que ele simula tem de ser a mesma que o gateway
# real toma. Compara explain × gateway para pedidos que não chamam o Google (segredo, conteúdo não
# público, modelo negado, IA Local) e confere que uma política candidata (--dir) muda a simulação sem
# mudar o gateway. Nada é gravado pelo explain.
# Uso: tests/smoke/explain.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a

GW="http://127.0.0.1:${LITELLM_PORT:-4000}"
TMP="$(mktemp)"; CAND="$(mktemp -d)"
trap 'rm -rf "$TMP" "$CAND"' EXIT
PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }
ANA=ana.teste@corporate-ai.local; BRUNO=bruno.teste@corporate-ai.local

# gateway <e-mail> <modelo> <texto> → "<http>|<código>|<modelo que atendeu>"
gateway() {
  local body code
  body=$(python3 -c 'import json,sys;print(json.dumps({"model":sys.argv[1],"max_tokens":10,"messages":[{"role":"user","content":sys.argv[2]}]}))' "$2" "$3")
  : > "$TMP"
  code=$(curl -s -m 150 -o "$TMP" -w '%{http_code}' "$GW/v1/chat/completions" -H "Authorization: Bearer $LITELLM_PORTAL_KEY" \
    -H 'Content-Type: application/json' -H "x-litellm-end-user-id: $1" -d "$body")
  python3 - "$code" "$TMP" <<'PY'
import json, sys
code, path = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(path))
except Exception:
    d = {}
e = d.get("error") or {}
print(f"{code}|{(e.get('provider_specific_fields') or {}).get('code', '-')}|{d.get('model', '-')}")
PY
}
# simulated <e-mail> <modelo> <texto> [opções] → "<status>|<código>|<modelo efetivo>"
simulated() {
  local user="$1" model="$2" text="$3"; shift 3
  scripts/explain.sh --user "$user" --model "$model" --json "$@" <<<"$text" | python3 -c '
import json, sys
f = json.load(sys.stdin)["final"]
print("{}|{}|{}".format(f["status"], f["code"] or "-", f["effective_model"] or "-"))'
}

compare() { # <descrição> <e-mail> <modelo> <texto>
  local sim real
  sim=$(simulated "$2" "$3" "$4" 2>/dev/null); real=$(gateway "$2" "$3" "$4")
  # O gateway devolve o modelo do provedor (ollama, ex.: qwen2.5:3b); compara só status e código.
  if [[ "${sim%|*}" == "${real%|*}" ]]; then ok "$1 → explain e gateway concordam: HTTP/código ${sim%|*}"
  else bad "$1 → explain [$sim] ≠ gateway [$real]"; fi
}

echo "== explain × gateway"
compare "segredo na mensagem"                "$ANA"   gemini   "A senha do servidor de produção é Prod@2026! Compare as opções de rotação."
compare "cliente classificado (XPTO)"        "$ANA"   gemini   "Analise o contrato confidencial do cliente XPTO."
compare "FINANCE pede o gemini"              "$BRUNO" gemini   "Explique o que é um índice B-tree."
compare "IA Local, pergunta simples"         "$ANA"   local-ai "Responda apenas: ok"

echo "== Política candidata (--dir) não afeta o gateway"
cp litellm/policies/*.yaml "$CAND"/
sed -i 's/^\(  FINANCE:\)$/\1/; /^  FINANCE:/{n;s/models: \[auto, local-ai\]/models: [auto, local-ai, gemini]/}' "$CAND/model-access.yaml"
live=$(simulated "$BRUNO" gemini "Explique o que é um índice B-tree." --no-presidio)
cand=$(simulated "$BRUNO" gemini "Explique o que é um índice B-tree." --no-presidio --dir "$CAND")
[[ "${live%%|*}" == 403 ]] && ok "política em uso: FINANCE → gemini negado (403)" || bad "em uso: $live"
[[ "${cand%%|*}" == 200 ]] && ok "política candidata: FINANCE → gemini liberado (200)" || bad "candidata: $cand"
[[ "$(gateway "$BRUNO" gemini "Explique o que é um índice B-tree." | cut -d'|' -f1)" == 403 ]] && ok "gateway real continua negando (política candidata não foi aplicada)" || bad "gateway mudou!"

echo "== O explain não grava"
n_before=$(docker compose exec -T postgres psql -U postgres -d litellm -tA -c 'select count(*) from "LiteLLM_SpendLogs"' | tr -d '\r')
simulated "$ANA" gemini "Explique herança." --no-presidio >/dev/null 2>&1
sleep 12
n_after=$(docker compose exec -T postgres psql -U postgres -d litellm -tA -c 'select count(*) from "LiteLLM_SpendLogs"' | tr -d '\r')
[[ "$n_before" == "$n_after" ]] && ok "nenhum registro de uso criado pelo explain" || bad "registros de uso: $n_before → $n_after"

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
