#!/usr/bin/env bash
# Administração de usuários da plataforma: a conta (LibreChat) e os grupos (litellm/policies/model-access.yaml).
#
#   scripts/users.sh list                                          # contas × grupos × modelos, com inconsistências
#   scripts/users.sh create <e-mail> <nome> <usuário> [--groups G1,G2] [--save]
#   scripts/users.sh groups <e-mail> set|add|remove <G1[,G2...]>   # grupos de modelos do usuário
#   scripts/users.sh groups <e-mail> default                       # tira a entrada: volta ao grupo padrão
#   scripts/users.sh reset-password <e-mail> [--save]              # nova senha (aleatória ou PASSWORD=...)
#   scripts/users.sh disable <e-mail>                              # bloqueia o login (senha desconhecida; encerra sessões)
#   scripts/users.sh delete <e-mail> [--purge] [--yes]             # bloqueia + tira dos grupos; --purge apaga TODOS os dados
#
# - Senhas: geradas aleatoriamente e exibidas uma vez (ou gravadas em .test-users com --save, arquivo
#   local, permissão 600, fora do git). PASSWORD=... define a senha. Nunca vão para logs/admin-actions.log.
# - Mudar grupos passa por scripts/policy-apply.sh: valida o conjunto, guarda a versão anterior e vale na
#   próxima requisição. O primeiro usuário criado no LibreChat vira administrador DO LIBRECHAT.
# - delete --purge usa o apagador oficial do LibreChat (interativo; apaga conversas, arquivos e dados do
#   usuário). Como não há Redis, o LibreChat é PARADO durante a exclusão (fora do ar por ~1 min).
# - Toda ação é registrada (sem segredos) em logs/admin-actions.log.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/admin-log.sh

LIB=scripts/lib/librechat
POLICY=litellm/policies/model-access.yaml

die() { echo "users: $*" >&2; exit 1; }
usage() { sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
need_email() { [[ "${1:-}" =~ ^[^[:space:]@]+@[^[:space:]@]+$ ]] || die "e-mail inválido: ${1:-<vazio>}"; }
lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
json_str() { printf '%s' "$1" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))'; }
new_password() { openssl rand -base64 18 | tr -d '/+=' | cut -c1-20; }
dc() { docker compose "$@"; }
policyctl() { dc run --rm --no-deps -T --entrypoint python3 litellm /app/tools/policyctl.py "$@"; }

librechat_up() { dc ps --status running --services | grep -qx librechat || die "o serviço librechat não está em execução (docker compose up -d)"; }

# Executa um script Node do LibreChat; variáveis (SG_EMAIL, SG_PASSWORD) vão por stdin, não por argumento.
lc_node() { # <arquivo.js> [NOME=valor ...]
  local js="$1"; shift
  { local kv; for kv in "$@"; do printf 'process.env.%s=%s;\n' "${kv%%=*}" "$(json_str "${kv#*=}")"; done; cat "$LIB/$js"; } \
    | dc exec -T -w /app/config librechat node -
}

save_credentials() { # <e-mail> <senha>
  ( umask 077; touch .test-users
    awk -v u="$1" '$1 != u' .test-users > .test-users.tmp && mv .test-users.tmp .test-users   # uma linha por e-mail
    printf '%s %s\n' "$1" "$2" >> .test-users )
}

show_or_save() { # <e-mail> <senha> <salvar: 1|0>
  if [[ "$3" == 1 ]]; then save_credentials "$1" "$2"; echo "users: credenciais de $1 gravadas em .test-users"
  else echo "users: senha de $1: $2   (exibida só agora; o usuário deve guardá-la)"; fi
}

apply_groups() { # <e-mail> <flags de policyctl users-edit...>
  local email="$1"; shift
  local tmp; tmp="$(mktemp)"
  if ! policyctl users-edit --email "$email" "$@" < "$POLICY" > "$tmp"; then rm -f "$tmp"; die "não foi possível editar os grupos de $email"; fi
  scripts/policy-apply.sh model-access "$tmp" || { rm -f "$tmp"; die "a mudança de grupos NÃO foi aplicada"; }
  rm -f "$tmp"
}

cmd_list() {
  librechat_up
  lc_node list-users.js | policyctl users-list
}

cmd_create() {
  local email name username groups="" save=0
  [[ $# -ge 3 ]] || usage
  email="$(lower "$1")"; name="$2"; username="$3"; shift 3
  while (( $# )); do
    case "$1" in
      --groups) groups="${2:?informe os grupos}"; shift 2 ;;
      --save) save=1; shift ;;
      *) usage ;;
    esac
  done
  need_email "$email"; librechat_up
  local password="${PASSWORD:-$(new_password)}"
  [[ ${#password} -ge 8 ]] || die "a senha deve ter ao menos 8 caracteres"
  dc exec -T librechat npm run --silent create-user -- "$email" "$name" "$username" "$password" --email-verified=true </dev/null
  sg_admin_log "users create $email groups=${groups:-<padrão>}"
  show_or_save "$email" "$password" "$save"
  if [[ -n "$groups" ]]; then apply_groups "$email" --set "$groups"; fi
}

cmd_groups() {
  local email action="${2:-}" list="${3:-}"
  email="$(lower "${1:-}")"; need_email "$email"
  case "$action" in
    set|add|remove) [[ -n "$list" ]] || usage; apply_groups "$email" "--$action" "$list"; sg_admin_log "users groups $email $action $list" ;;
    default) apply_groups "$email" --delete; sg_admin_log "users groups $email default" ;;
    *) usage ;;
  esac
}

cmd_reset_password() {
  local email save=0
  email="$(lower "${1:-}")"; need_email "$email"; shift
  while (( $# )); do case "$1" in --save) save=1; shift ;; *) usage ;; esac; done
  librechat_up
  local password="${PASSWORD:-$(new_password)}"
  [[ ${#password} -ge 8 ]] || die "a senha deve ter ao menos 8 caracteres"
  lc_node set-password.js "SG_EMAIL=$email" "SG_PASSWORD=$password" | grep -E '^@@OK@@' >/dev/null \
    || die "não foi possível redefinir a senha (a conta existe? use: scripts/users.sh list)"
  sg_admin_log "users reset-password $email"
  show_or_save "$email" "$password" "$save"
}

cmd_disable() {
  local email; email="$(lower "${1:-}")"; need_email "$email"; librechat_up
  lc_node set-password.js "SG_EMAIL=$email" "SG_PASSWORD=$(new_password)$(new_password)" | grep -E '^@@OK@@' >/dev/null \
    || die "não foi possível bloquear a conta (ela existe? use: scripts/users.sh list)"
  sg_admin_log "users disable $email"
  echo "users: $email bloqueado: a senha foi trocada por um valor que ninguém conhece e as sessões foram encerradas."
  echo "       Para liberar de novo: scripts/users.sh reset-password $email"
}

cmd_delete() {
  local email purge=0 yes=0
  email="$(lower "${1:-}")"; need_email "$email"; shift
  while (( $# )); do case "$1" in --purge) purge=1; shift ;; --yes) yes=1; shift ;; *) usage ;; esac; done
  if (( ! yes )); then
    [[ -t 0 ]] || die "sem terminal: confirme com --yes"
    read -r -p "Remover $email (bloquear a conta e tirá-la dos grupos$( ((purge)) && echo ', APAGAR TODOS OS DADOS' ))? Digite o e-mail para confirmar: " answer
    [[ "$(lower "$answer")" == "$email" ]] || die "cancelado"
  fi
  cmd_disable "$email"
  if grep -qiF "$email" "$POLICY"; then apply_groups "$email" --delete; else echo "users: $email não tinha entrada em model-access.yaml."; fi
  sg_admin_log "users delete $email purge=$purge"
  if (( purge )); then
    [[ -t 0 ]] || die "--purge exige terminal: o apagador do LibreChat é interativo"
    echo "users: parando o LibreChat para apagar os dados (sem Redis, o apagador exige o app parado)..."
    trap 'dc start librechat >/dev/null 2>&1 || true' EXIT
    dc stop librechat >/dev/null
    dc run --rm --no-deps librechat npm run delete-user -- "$email"
    echo "users: reiniciando o LibreChat..."
    dc start librechat >/dev/null
    trap - EXIT
  else
    echo "users: a conta foi bloqueada e removida dos grupos; as conversas e arquivos continuam guardados."
    echo "       Para apagar tudo (LGPD): scripts/users.sh delete $email --purge"
  fi
}

(( $# )) || usage
command="$1"; shift
case "$command" in
  list) cmd_list ;;
  create) cmd_create "$@" ;;
  groups) cmd_groups "$@" ;;
  reset-password) cmd_reset_password "$@" ;;
  disable) cmd_disable "$@" ;;
  delete) cmd_delete "$@" ;;
  -h|--help) usage ;;
  *) usage ;;
esac
