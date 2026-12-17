#!/usr/bin/env bash
# Testes de fumaça da IA Local remota (Ollama na máquina da GPU), a partir do servidor principal:
#   - o servidor alcança LOCAL_AI_URL e o modelo está disponível;
#   - o gateway responde pelo modelo local-ai (a resposta vem da máquina da GPU);
#   - o modelo está carregado na GPU (não na CPU).
# O que este teste NÃO consegue provar sozinho: que OUTRA máquina da LAN é bloqueada pelo firewall.
# Faça o teste manual descrito em local-ai-host/README.md (curl a partir de outra máquina → deve falhar).
# Uso: tests/smoke/local-ai-remote.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a

GW="http://127.0.0.1:${LITELLM_PORT:-4000}"
MODEL="${LOCAL_AI_MODEL:-qwen2.5:3b}"
PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }

echo "== Ollama em $LOCAL_AI_URL"
tags=$(docker compose exec -T litellm python3 -c "
import os, urllib.request
print(urllib.request.urlopen(os.environ['LOCAL_AI_URL'].rstrip('/') + '/api/tags', timeout=8).read().decode())" 2>&1)
if grep -q "\"$MODEL" <<<"$tags"; then ok "servidor alcança o Ollama e o modelo $MODEL está disponível"
else bad "Ollama inacessível ou sem o modelo $MODEL: $(head -c 200 <<<"$tags")"; fi

echo "== Gateway → local-ai"
code=$(curl -s -m 120 -o /tmp/local-ai-remote.json -w '%{http_code}' "$GW/v1/chat/completions" \
  -H "Authorization: Bearer $LITELLM_PORTAL_KEY" -H 'Content-Type: application/json' \
  -H 'x-litellm-end-user-id: local-ai-remote@smoke.local' \
  -d '{"model":"local-ai","max_tokens":20,"messages":[{"role":"user","content":"Responda apenas: ok"}]}')
[[ "$code" == 200 ]] && ok "local-ai responde pelo gateway (HTTP 200)" || bad "local-ai → HTTP $code: $(head -c 200 /tmp/local-ai-remote.json)"
rm -f /tmp/local-ai-remote.json

echo "== Modelo na GPU"
ps=$(docker compose exec -T litellm python3 -c "
import json, os, urllib.request
for m in json.load(urllib.request.urlopen(os.environ['LOCAL_AI_URL'].rstrip('/') + '/api/ps', timeout=8)).get('models', []):
    print(m.get('name'), m.get('size', 0), m.get('size_vram', 0))" 2>&1)
read -r _ size vram <<<"$(grep -m1 "$MODEL" <<<"$ps")"
if [[ -n "${size:-}" && "${size:-0}" -gt 0 && "${vram:-0}" -ge $(( size * 9 / 10 )) ]]; then ok "modelo carregado na GPU (VRAM $vram de $size bytes)"
else bad "modelo não está (todo) na GPU: ${ps:-nenhum modelo carregado}"; fi

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
