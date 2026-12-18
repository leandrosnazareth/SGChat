#!/usr/bin/env bash
# Registro das ações administrativas (criar usuário, aplicar política...) em logs/admin-actions.log:
# data UTC, usuário do sistema operacional e ação. NUNCA grave senhas nem conteúdo de conversas aqui.
# Uso: . scripts/lib/admin-log.sh   (a partir da raiz do repositório); sg_admin_log "ação detalhada"

sg_admin_log() {
  mkdir -p logs
  printf '%s %s@%s %s\n' "$(date -u +%FT%TZ)" "${USER:-${LOGNAME:-?}}" "$(hostname)" "$*" >> logs/admin-actions.log
}
