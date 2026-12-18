#!/usr/bin/env bash
# Teste de fumaça do scripts/users.sh, contra a stack real, com um usuário temporário: criar (com grupos),
# listar, mudar grupos, redefinir a senha, bloquear e remover — conferindo o login real no LibreChat e o
# model-access.yaml (restaurado ao fim). Faz 4 tentativas de login (o LibreChat limita 7 por IP em 5 min).
# Não usa --purge (apagar dados exige terminal e para o LibreChat).
# Uso: tests/smoke/users.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
. scripts/lib/common.sh
sg_ensure_ca || { echo "CA do Caddy indisponível"; exit 2; }

POLICY=litellm/policies/model-access.yaml
BACKUP="$(mktemp)"; cp -p "$POLICY" "$BACKUP"
RUN="usr-$(date +%s)"
EMAIL="$RUN@smoke.local"
trap 'cp -p "$BACKUP" "$POLICY"; touch "$POLICY"; rm -f "$BACKUP"; scripts/users.sh disable "$EMAIL" >/dev/null 2>&1 || true' EXIT
PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }

login_code() { # <senha> → HTTP do login no LibreChat
  sg_curl -s -m 30 -o /dev/null -w '%{http_code}' -X POST "$CHAT_URL/api/auth/login" -H 'Content-Type: application/json' \
    -d "{\"email\":\"$EMAIL\",\"password\":\"$1\"}"
}
groups_in_policy() { grep -i -F "$EMAIL" "$POLICY" | head -1 | sed 's/.*: *//'; }

echo "== Criar com grupos"
out=$(PASSWORD="Inicial-$RUN-Aa1" scripts/users.sh create "$EMAIL" "Teste Usuario" "$RUN" --groups FINANCE 2>&1)
[[ "$out" == *"senha de $EMAIL"* ]] && ok "conta criada e senha exibida uma vez" || bad "create: $(tail -3 <<<"$out")"
[[ "$(groups_in_policy)" == "[FINANCE]" ]] && ok "model-access.yaml: $EMAIL → [FINANCE]" || bad "grupos na política: $(groups_in_policy)"
[[ "$(login_code "Inicial-$RUN-Aa1")" == 200 ]] && ok "login com a senha inicial → 200" || bad "login inicial falhou"
grep -q "users create $EMAIL" logs/admin-actions.log && ok "ação registrada em admin-actions.log" || bad "sem registro da criação"
grep -q "Inicial-$RUN" logs/admin-actions.log && bad "a senha foi parar no log!" || ok "a senha não aparece no log"

echo "== Listar"
list=$(scripts/users.sh list 2>&1)
grep -q "$EMAIL" <<<"$list" && ok "list mostra a conta" || bad "list sem a conta"
grep -E "^$EMAIL " <<<"$list" | grep -q "FINANCE" && ok "list mostra o grupo FINANCE" || bad "list sem o grupo"

echo "== Grupos"
scripts/users.sh groups "$EMAIL" add USER >/dev/null 2>&1
[[ "$(groups_in_policy)" == "[FINANCE, USER]" ]] && ok "add USER → [FINANCE, USER]" || bad "add: $(groups_in_policy)"
scripts/users.sh groups "$EMAIL" remove FINANCE >/dev/null 2>&1
[[ "$(groups_in_policy)" == "[USER]" ]] && ok "remove FINANCE → [USER]" || bad "remove: $(groups_in_policy)"
scripts/users.sh groups "$EMAIL" set GRUPO_QUE_NAO_EXISTE >/dev/null 2>&1 && bad "aceitou grupo inexistente" || ok "grupo inexistente recusado pela validação"
[[ "$(groups_in_policy)" == "[USER]" ]] && ok "a política não mudou após o pedido recusado" || bad "política alterada: $(groups_in_policy)"
scripts/users.sh groups "$EMAIL" default >/dev/null 2>&1
[[ -z "$(groups_in_policy)" ]] && ok "default → entrada removida (volta ao grupo padrão)" || bad "default: $(groups_in_policy)"

echo "== Redefinir a senha"
PASSWORD="Nova-$RUN-Bb2" scripts/users.sh reset-password "$EMAIL" >/dev/null 2>&1
[[ "$(login_code "Inicial-$RUN-Aa1")" != 200 ]] && ok "a senha antiga deixou de valer" || bad "senha antiga ainda vale"
[[ "$(login_code "Nova-$RUN-Bb2")" == 200 ]] && ok "login com a senha nova → 200" || bad "senha nova não funciona"

echo "== Bloquear"
scripts/users.sh disable "$EMAIL" >/dev/null 2>&1
[[ "$(login_code "Nova-$RUN-Bb2")" != 200 ]] && ok "conta bloqueada: a senha anterior não entra mais" || bad "conta bloqueada ainda entra"

echo "== Remover (sem --purge)"
scripts/users.sh groups "$EMAIL" set USER >/dev/null 2>&1
scripts/users.sh delete "$EMAIL" --yes >/dev/null 2>&1 && ok "delete --yes terminou" || bad "delete falhou"
[[ -z "$(groups_in_policy)" ]] && ok "delete tirou a entrada dos grupos" || bad "entrada ainda na política"

echo "== A política volta ao estado original"
cp -p "$BACKUP" "$POLICY"; touch "$POLICY"
git diff --quiet -- "$POLICY" && ok "model-access.yaml igual ao versionado" || echo "  · model-access.yaml difere do versionado (havia mudanças locais antes do teste)"

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
