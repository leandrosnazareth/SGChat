#!/usr/bin/env bash
# Restaura um backup feito por scripts/backup.sh. SUBSTITUI os dados atuais dos componentes escolhidos.
#
#   scripts/restore.sh --list                       # backups disponíveis
#   scripts/restore.sh <pasta|latest> [--only postgres,mongodb,clickhouse,minio,volumes] [--yes]
#
# Sem --only restaura tudo, exceto a configuração (.env e políticas: ficam em <pasta>/env e
# <pasta>/config.tar.gz para você conferir e copiar à mão; nada é sobrescrito automaticamente).
# Antes de restaurar: confere SHA256SUMS, para os serviços que escrevem nos dados (a plataforma
# fica FORA DO AR durante a restauração) e pede confirmação. No fim sobe tudo de novo e, se o
# PostgreSQL foi restaurado, verifica a cadeia de hashes da trilha de auditoria.
#
# Servidor novo (desastre): suba só os armazenamentos (docker compose up -d postgres mongodb clickhouse
# minio), restaure, e então `docker compose up -d`. Restaure caddy-data (volumes) ANTES de subir o
# caddy para manter a mesma CA, ou os navegadores terão de confiar numa CA nova.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a

BACKUP_DIR="${BACKUP_DIR:-$PWD/backups}"
PROJECT=sgchat
ALL=(postgres mongodb clickhouse minio volumes)
VOLUMES=(caddy-data librechat-uploads librechat-images)

log() { printf '[%s] restore: %s\n' "$(date -u +%T)" "$*"; }
die() { printf '[%s] restore: ERRO: %s\n' "$(date -u +%T)" "$*" >&2; exit 1; }
dc()  { docker compose "$@"; }

if [[ "${1:-}" == "--list" ]]; then
  for d in "$BACKUP_DIR"/[0-9]*-[0-9]*; do
    [[ -f "$d/MANIFEST" ]] && printf '%s  %s  %s\n' "$(basename "$d")" "$(du -sh "$d" | cut -f1)" "$(sed -n 's/^git_commit=/commit /p' "$d/MANIFEST")"
  done
  exit 0
fi

SRC="${1:-}"; [[ -n "$SRC" ]] || die "uso: scripts/restore.sh <pasta|latest> [--only a,b] [--yes]  |  --list"
shift
[[ -d "$SRC" ]] || SRC="$BACKUP_DIR/$SRC"
SRC="$(cd "$SRC" 2>/dev/null && pwd -P)" || die "pasta de backup não encontrada"
[[ -f "$SRC/MANIFEST" ]] || die "$SRC não é um backup do SGChat (sem MANIFEST)"

ONLY=("${ALL[@]}"); YES=0
while (( $# )); do
  case "$1" in
    --only) IFS=, read -r -a ONLY <<<"${2:?informe os componentes}"; shift 2 ;;
    --yes) YES=1; shift ;;
    *) die "argumento desconhecido: $1" ;;
  esac
done
for c in "${ONLY[@]}"; do [[ " ${ALL[*]} " == *" $c "* ]] || die "componente desconhecido: $c (use: ${ALL[*]})"; done
wants() { [[ " ${ONLY[*]} " == *" $1 "* ]]; }

log "conferindo integridade (SHA256SUMS)"
( cd "$SRC" && sha256sum -c --quiet SHA256SUMS ) || die "backup corrompido: SHA256SUMS não confere"

echo "Backup: $SRC"
sed -n '2,3p' "$SRC/MANIFEST"
echo "Componentes a restaurar (SUBSTITUI os dados atuais): ${ONLY[*]}"
echo "A plataforma ficará fora do ar durante a restauração."
if (( ! YES )); then
  read -r -p "Digite 'restaurar' para continuar: " answer
  [[ "$answer" == restaurar ]] || die "cancelado"
fi

# Para tudo que escreve nos dados; os armazenamentos continuam no ar.
log "parando os serviços de aplicação"
dc stop caddy audit-portal librechat litellm langfuse-web langfuse-worker >/dev/null 2>&1 || true

if wants postgres; then
  log "PostgreSQL: papéis"
  dc exec -T postgres psql -U postgres -q < "$SRC/postgres-globals.sql" >/dev/null 2>&1 || true   # papéis já existentes: ignora
  for dump in "$SRC"/postgres-*.dump; do
    db="$(basename "$dump" .dump)"; db="${db#postgres-}"
    log "PostgreSQL: banco $db"
    dc exec -T postgres psql -U postgres -q -c "DROP DATABASE IF EXISTS \"$db\" WITH (FORCE)"
    dc exec -T postgres pg_restore -U postgres --create -d postgres --exit-on-error < "$dump"
  done
fi

if wants mongodb; then
  log "MongoDB"
  dc exec -T mongodb mongorestore --archive --gzip --drop --quiet < "$SRC/mongodb.archive.gz"
fi

if wants clickhouse; then
  log "ClickHouse"
  CH_NAME="$(sed -n 's/^clickhouse_backup=//p' "$SRC/MANIFEST")"
  [[ -d "$SRC/clickhouse/$CH_NAME" ]] || die "backup do ClickHouse ausente em $SRC/clickhouse"
  dc exec -T clickhouse sh -c "mkdir -p /var/lib/clickhouse/backups"
  dc cp "$SRC/clickhouse/$CH_NAME" clickhouse:/var/lib/clickhouse/backups/
  dc exec -T -u 0 clickhouse chown -R 101:101 "/var/lib/clickhouse/backups/$CH_NAME"   # docker cp grava como root
  # Substitui o conteúdo: apaga as tabelas atuais do banco default e restaura do backup.
  dc exec -T -e CH_NAME="$CH_NAME" clickhouse sh -s <<'EOS' >/dev/null
set -e
ch() { clickhouse-client --user clickhouse --password "$CLICKHOUSE_PASSWORD" "$@"; }
for t in $(ch -q "SELECT name FROM system.tables WHERE database = 'default'"); do ch -q "DROP TABLE default.\`$t\` SYNC"; done
ch -q "RESTORE DATABASE default FROM File('$CH_NAME')"
rm -rf "/var/lib/clickhouse/backups/$CH_NAME"
EOS
fi

if wants minio; then
  log "MinIO"
  dc exec -T minio sh -c 'rm -rf /tmp/restore-minio; mkdir -p /tmp/restore-minio'
  dc cp "$SRC/minio/langfuse/." minio:/tmp/restore-minio
  dc exec -T minio sh -c 'MC_HOST_local="http://minio:${MINIO_ROOT_PASSWORD}@localhost:9000" mc mirror --quiet --overwrite --remove /tmp/restore-minio local/langfuse >/dev/null; rm -rf /tmp/restore-minio'
fi

if wants volumes; then
  HELPER_IMAGE="$(dc config --images | grep -m1 '^caddy:' || true)"
  [[ -n "$HELPER_IMAGE" ]] || die "imagem auxiliar (caddy) não encontrada"
  for vol in "${VOLUMES[@]}"; do
    [[ -f "$SRC/volume-$vol.tar.gz" ]] || { log "volume $vol: sem arquivo no backup, ignorado"; continue; }
    log "volume $vol"
    docker run --rm -v "${PROJECT}_${vol}:/v" -v "$SRC:/in:ro" --entrypoint sh "$HELPER_IMAGE" \
      -c "find /v -mindepth 1 -delete && tar xzf /in/volume-$vol.tar.gz -C /v"
  done
fi

log "subindo a plataforma"
dc up -d >/dev/null
log "aguardando os serviços (scripts/healthcheck.sh)"
for _ in $(seq 1 40); do scripts/healthcheck.sh >/dev/null 2>&1 && break; sleep 6; done
scripts/healthcheck.sh || log "AVISO: healthcheck com falhas; veja a saída acima"

if wants postgres; then
  log "verificando a cadeia de hashes da trilha de auditoria"
  scripts/audit-access-verify.sh
fi
log "concluído. Configuração do backup (não aplicada): $SRC/env e $SRC/config.tar.gz"
