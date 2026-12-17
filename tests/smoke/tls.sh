#!/usr/bin/env bash
# Testes de fumaça do acesso HTTPS (Caddy) e do IP real na trilha de auditoria, contra a
# stack real. Não chama modelos.
#   - só o Caddy publica as portas dos portais; os containers dos portais não publicam nada;
#   - o certificado é válido para o IP do servidor, assinado pela CA interna exportada;
#   - sem a CA, o certificado é recusado (nada de verificação desligada nos scripts);
#   - HTTP puro na porta HTTPS não devolve conteúdo da aplicação;
#   - um X-Forwarded-For forjado pelo cliente não altera o IP gravado na trilha.
# Para validar o IP de verdade, faça também o teste manual de OUTRA máquina da LAN (ver docs/operations.md).
# Uso: tests/smoke/tls.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
. scripts/lib/common.sh
sg_ensure_ca || { echo "CA do Caddy indisponível"; exit 2; }

PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }
expect() { [[ "$3" == "$2" ]] && ok "$1 → $3" || bad "$1 → esperado [$2], obtido [$3]"; }
sql() { docker compose exec -T postgres psql -U postgres -d audit -tA -F '|' -c "$1" 2>&1 || true; }

echo "== Portas publicadas"
published=$(docker compose ps --format json | python3 -c '
import json, sys
for line in sys.stdin:
    if not line.strip():
        continue
    r = json.loads(line)
    for p in r.get("Publishers") or []:
        if p.get("PublishedPort"):
            print(r["Service"], p["PublishedPort"])')
for svc in librechat langfuse-web audit-portal; do
  grep -q "^$svc " <<<"$published" && bad "$svc publica porta no host" || ok "$svc não publica porta no host"
done
for port in "${LIBRECHAT_PORT:-3080}" "${LANGFUSE_PORT:-3000}" "${AUDIT_PORTAL_PORT:-3090}"; do
  grep -q "^caddy $port\$" <<<"$published" && ok "caddy publica a porta $port" || bad "caddy não publica a porta $port"
done

echo "== Certificado"
for url in "$CHAT_URL" "$LANGFUSE_URL" "$AUDIT_URL"; do
  hostport="${url#https://}"
  if echo | openssl s_client -connect "$hostport" -servername "$SERVER_HOST" -CAfile "$SGCHAT_CA_FILE" \
       -verify_ip "$SERVER_HOST" -verify_return_error >/dev/null 2>&1; then
    ok "$url: certificado válido para o IP $SERVER_HOST (CA interna)"
  else
    bad "$url: certificado não validou para $SERVER_HOST com a CA exportada"
  fi
  code=$(curl -s -m 15 -o /dev/null -w '%{http_code}' "$url/" 2>/dev/null); rc=$?
  [[ "$rc" != 0 || "$code" == 000 ]] && ok "$url: sem a CA, o certificado é recusado" || bad "$url: aceito sem a CA (HTTP $code)"
done

echo "== Aplicações atrás do Caddy"
expect "LibreChat /health" 200 "$(sg_curl -s -m 15 -o /dev/null -w '%{http_code}' "$CHAT_URL/health")"
expect "Langfuse /api/public/health" 200 "$(sg_curl -s -m 15 -o /dev/null -w '%{http_code}' "$LANGFUSE_URL/api/public/health")"
expect "Portal de auditoria /health" 200 "$(sg_curl -s -m 15 -o /dev/null -w '%{http_code}' "$AUDIT_URL/health")"
code=$(curl -s -m 15 -o /dev/null -w '%{http_code}' "http://${SERVER_HOST}:${AUDIT_PORTAL_PORT:-3090}/health" 2>/dev/null)
[[ "$code" != 200 ]] && ok "HTTP puro na porta HTTPS não alcança a aplicação (HTTP $code)" || bad "HTTP puro alcançou o portal de auditoria"

echo "== IP na trilha de auditoria"
START=$(sql "SELECT coalesce(max(id), 0) FROM audit.access_log")
FORGED=203.0.113.99
sg_curl -s -m 30 -o /dev/null -X POST "$AUDIT_URL/api/login" -H 'Content-Type: application/json' \
  -H "X-Forwarded-For: $FORGED" -d '{"email":"tls-smoke@invalido.local","password":"senha-errada-123"}'
ip=$(sql "SELECT coalesce(client_ip, '') FROM audit.access_log WHERE id > $START AND action = 'LOGIN' ORDER BY id DESC LIMIT 1")
if [[ -z "$ip" ]]; then
  bad "nenhum evento LOGIN gravado na trilha"
elif [[ "$ip" == "$FORGED" ]]; then
  bad "o IP forjado em X-Forwarded-For foi gravado na trilha ($ip)"
elif [[ "$ip" == "${CADDY_IP:-172.29.0.2}" ]]; then
  bad "a trilha gravou o IP do Caddy ($ip) em vez do cliente: FORWARDED_ALLOW_IPS/--proxy-headers"
else
  ok "IP gravado na trilha: $ip (não é o forjado nem o do proxy)"
fi

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
