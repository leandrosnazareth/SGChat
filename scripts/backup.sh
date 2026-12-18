#!/usr/bin/env bash
# Backup A QUENTE da plataforma, sem parar serviços (a auditoria continua gravando):
#   - PostgreSQL: pg_dump -Fc de cada banco (langfuse, litellm, audit) + papéis (globals);
#   - MongoDB (LibreChat): mongodump --archive;
#   - ClickHouse (traces do Langfuse): BACKUP DATABASE nativo;
#   - MinIO (eventos e mídia do Langfuse): mc mirror;
#   - volumes: caddy-data (a CA interna: perdê-la obriga a reinstalar o certificado nos clientes),
#     librechat-uploads, librechat-images;
#   - configuração: .env (segredos!), políticas e arquivos de configuração.
# Não entram (reconstruíveis): Meilisearch (índice de busca), Redis (fila do Langfuse), modelos do
# Ollama (outra máquina) e logs.
#
#   scripts/backup.sh
#
# Destino: BACKUP_DIR (padrão ./backups). Cada backup é uma pasta AAAAMMDD-HHMMSS (UTC) com
# MANIFEST e SHA256SUMS, criada de forma atômica (um backup incompleto nunca aparece como válido).
# Retenção: BACKUP_KEEP_DAILY (7) e BACKUP_KEEP_WEEKLY (4). Os backups contêm CONVERSAS e SEGREDOS:
# a pasta é criada com permissão 700; proteja o disco/volume de destino.
#
# Agendamento (cron do host, todo dia às 03:00):
#   0 3 * * * cd /caminho/do/SGChat && scripts/backup.sh >> backups/backup.log 2>&1
# Falha = saída ≠ 0 (use o aviso do seu cron/monitoramento). Restauração: scripts/restore.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
umask 077

BACKUP_DIR="${BACKUP_DIR:-$PWD/backups}"
KEEP_DAILY="${BACKUP_KEEP_DAILY:-7}"
KEEP_WEEKLY="${BACKUP_KEEP_WEEKLY:-4}"
MIN_FREE_GB="${BACKUP_MIN_FREE_GB:-5}"
PROJECT=sgchat                                   # `name:` do docker-compose.yml
STAMP="$(date -u +%Y%m%d-%H%M%S)"
VOLUMES=(caddy-data librechat-uploads librechat-images)

log() { printf '[%s] backup: %s\n' "$(date -u +%T)" "$*"; }
die() { printf '[%s] backup: ERRO: %s\n' "$(date -u +%T)" "$*" >&2; exit 1; }
dc()  { docker compose "$@"; }

mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"

# Uma execução por vez.
exec 9>"$BACKUP_DIR/.lock"
flock -n 9 || die "outro backup está em andamento ($BACKUP_DIR/.lock)"

# Espaço livre.
avail_kb="$(df -Pk "$BACKUP_DIR" | awk 'NR==2 {print $4}')"
(( avail_kb >= MIN_FREE_GB * 1024 * 1024 )) || die "menos de ${MIN_FREE_GB} GB livres em $BACKUP_DIR (BACKUP_MIN_FREE_GB)"

# Os armazenamentos precisam estar no ar.
running="$(dc ps --status running --services)"
for svc in postgres mongodb clickhouse minio; do
  grep -qx "$svc" <<<"$running" || die "serviço $svc não está em execução"
done

WORK="$BACKUP_DIR/.tmp-$STAMP"
trap '[[ -d "$WORK" ]] && rm -rf "$WORK"' EXIT
mkdir -p "$WORK"
log "início → $BACKUP_DIR/$STAMP"

# --- PostgreSQL ---------------------------------------------------------------------------
log "PostgreSQL: papéis e bancos"
dc exec -T postgres pg_dumpall -U postgres --globals-only > "$WORK/postgres-globals.sql"
mapfile -t DATABASES < <(dc exec -T postgres psql -U postgres -tA \
  -c "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres' ORDER BY 1" | tr -d '\r')
(( ${#DATABASES[@]} > 0 )) || die "nenhum banco de aplicação encontrado no PostgreSQL"
for db in "${DATABASES[@]}"; do
  dc exec -T postgres pg_dump -U postgres -Fc -d "$db" > "$WORK/postgres-$db.dump"
  log "  banco $db: $(du -h "$WORK/postgres-$db.dump" | cut -f1)"
done

# --- MongoDB ------------------------------------------------------------------------------
log "MongoDB (LibreChat)"
dc exec -T mongodb mongodump --archive --gzip --quiet > "$WORK/mongodb.archive.gz"

# --- ClickHouse ---------------------------------------------------------------------------
log "ClickHouse (traces do Langfuse)"
CH_NAME="sgchat-$STAMP"
dc exec -T -e CH_NAME="$CH_NAME" clickhouse sh -s <<'EOS' >/dev/null
set -e
mkdir -p /var/lib/clickhouse/backups
clickhouse-client --user clickhouse --password "$CLICKHOUSE_PASSWORD" -q "BACKUP DATABASE default TO File('$CH_NAME')"
EOS
mkdir -p "$WORK/clickhouse"
dc cp "clickhouse:/var/lib/clickhouse/backups/$CH_NAME" "$WORK/clickhouse/"
dc exec -T clickhouse rm -rf "/var/lib/clickhouse/backups/$CH_NAME" || true
[[ -d "$WORK/clickhouse/$CH_NAME" ]] || die "backup do ClickHouse não foi copiado"

# --- MinIO --------------------------------------------------------------------------------
log "MinIO (eventos e mídia do Langfuse)"
dc exec -T minio sh -c 'rm -rf /tmp/backup-minio; mkdir -p /tmp/backup-minio; MC_HOST_local="http://minio:${MINIO_ROOT_PASSWORD}@localhost:9000" mc mirror --quiet --overwrite local/langfuse /tmp/backup-minio >/dev/null'
mkdir -p "$WORK/minio"
dc cp minio:/tmp/backup-minio "$WORK/minio/langfuse"
dc exec -T minio rm -rf /tmp/backup-minio || true

# --- Volumes ------------------------------------------------------------------------------
log "Volumes: ${VOLUMES[*]}"
HELPER_IMAGE="$(dc config --images | grep -m1 '^caddy:' || true)"
[[ -n "$HELPER_IMAGE" ]] || die "imagem auxiliar (caddy) não encontrada em docker compose config --images"
for vol in "${VOLUMES[@]}"; do
  docker run --rm -v "${PROJECT}_${vol}:/v:ro" -v "$WORK:/out" --entrypoint sh "$HELPER_IMAGE" \
    -c "tar czf /out/volume-$vol.tar.gz -C /v . && chown $(id -u):$(id -g) /out/volume-$vol.tar.gz"
done

# --- Configuração -------------------------------------------------------------------------
log "Configuração (.env e políticas)"
cp -p .env "$WORK/env"; chmod 600 "$WORK/env"
tar czf "$WORK/config.tar.gz" --exclude='.history' litellm/policies audit-portal/policy caddy clickhouse/config.d

# --- Manifesto, somas e publicação atômica ---------------------------------------------------
{
  echo "sgchat-backup 1"
  echo "created_at_utc=$(date -u +%FT%TZ)"
  echo "host=$(hostname)"
  echo "git_commit=$(git rev-parse --short HEAD 2>/dev/null || echo desconhecido)"
  echo "databases=${DATABASES[*]}"
  echo "volumes=${VOLUMES[*]}"
  echo "clickhouse_backup=$CH_NAME"
  echo "images:"; dc config --images | sort -u | sed 's/^/  /'
} > "$WORK/MANIFEST"
( cd "$WORK" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS )

mv "$WORK" "$BACKUP_DIR/$STAMP"
trap - EXIT
ln -sfn "$STAMP" "$BACKUP_DIR/latest"
log "concluído: $BACKUP_DIR/$STAMP ($(du -sh "$BACKUP_DIR/$STAMP" | cut -f1))"

python3 scripts/lib/backup_prune.py "$BACKUP_DIR" "$KEEP_DAILY" "$KEEP_WEEKLY"
