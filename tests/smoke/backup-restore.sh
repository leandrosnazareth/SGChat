#!/usr/bin/env bash
# Teste de fumaça de backup e restauração, contra a stack real. Grava marcadores em cada armazenamento
# (PostgreSQL/langfuse, MongoDB/LibreChat, ClickHouse, MinIO e um volume), faz o backup, APAGA os
# marcadores, restaura o backup e confere que voltaram. A trilha de auditoria deve continuar íntegra.
#
# ATENÇÃO: a restauração SUBSTITUI os dados atuais pelos do backup que o teste acabou de fazer e deixa
# a plataforma fora do ar por alguns minutos. Dados gravados entre o backup e a restauração são perdidos.
# Rode em homologação ou fora do horário de uso, e só com a confirmação explícita:
#
#   BACKUP_SMOKE_CONFIRM=sim tests/smoke/backup-restore.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a

if [[ "${BACKUP_SMOKE_CONFIRM:-}" != sim ]]; then
  sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
fi

PASS=0; FAIL=0
ok()  { echo "  ✔ $*"; PASS=$((PASS + 1)); }
bad() { echo "  ✘ $*"; FAIL=$((FAIL + 1)); }
expect() { [[ "$3" == "$2" ]] && ok "$1 → $3" || bad "$1 → esperado [$2], obtido [$3]"; }

RUN="bk-$(date +%s)"
DEST="$(mktemp -d)"
export BACKUP_DIR="$DEST"
HELPER_IMAGE="$(docker compose config --images | grep -m1 '^caddy:')"
UPLOADS_VOL=sgchat_librechat-uploads
MC='MC_HOST_local="http://minio:${MINIO_ROOT_PASSWORD}@localhost:9000" mc'

pg()    { docker compose exec -T postgres psql -U postgres -d langfuse -tA -c "$1" 2>&1 | tr -d '\r'; }
mongo() { docker compose exec -T mongodb mongosh --quiet --eval "$1" 2>&1 | tr -d '\r'; }
ch()    { docker compose exec -T clickhouse sh -c "clickhouse-client --user clickhouse --password \"\$CLICKHOUSE_PASSWORD\" -q \"$1\"" 2>&1 | tr -d '\r'; }
minio() { docker compose exec -T minio sh -c "$MC $1" 2>&1 | tr -d '\r'; }

marker_set() {
  pg "CREATE SCHEMA IF NOT EXISTS backup_smoke; CREATE TABLE IF NOT EXISTS backup_smoke.m (v text); INSERT INTO backup_smoke.m VALUES ('$RUN')" >/dev/null
  mongo "db.getSiblingDB('LibreChat').backup_smoke.insertOne({run: '$RUN'})" >/dev/null
  ch "CREATE TABLE IF NOT EXISTS default.backup_smoke (v String) ENGINE = MergeTree ORDER BY v" >/dev/null
  ch "INSERT INTO default.backup_smoke VALUES ('$RUN')" >/dev/null
  docker compose exec -T minio sh -c "echo $RUN > /tmp/backup-smoke.txt; $MC cp /tmp/backup-smoke.txt local/langfuse/backup-smoke/$RUN.txt; rm -f /tmp/backup-smoke.txt" >/dev/null 2>&1
  docker run --rm -v "$UPLOADS_VOL:/v" --entrypoint sh "$HELPER_IMAGE" -c "echo $RUN > /v/backup-smoke-$RUN.txt"
}
marker_clear() {
  pg "DROP SCHEMA IF EXISTS backup_smoke CASCADE" >/dev/null
  mongo "db.getSiblingDB('LibreChat').backup_smoke.drop()" >/dev/null
  ch "DROP TABLE IF EXISTS default.backup_smoke SYNC" >/dev/null
  minio "rm --force local/langfuse/backup-smoke/$RUN.txt" >/dev/null
  docker run --rm -v "$UPLOADS_VOL:/v" --entrypoint sh "$HELPER_IMAGE" -c "rm -f /v/backup-smoke-$RUN.txt"
}
marker_check() { # <esperado: sim|nao>
  local want="$1" got
  [[ "$(pg "SELECT count(*) FROM backup_smoke.m WHERE v = '$RUN'" | tail -1)" == 1 ]] && got=sim || got=nao
  [[ "$got" == "$want" ]] && ok "PostgreSQL: marcador ${want/sim/presente}" || bad "PostgreSQL: marcador (esperado $want, obtido $got)"
  [[ "$(mongo "db.getSiblingDB('LibreChat').backup_smoke.countDocuments({run: '$RUN'})" | tail -1)" == 1 ]] && got=sim || got=nao
  [[ "$got" == "$want" ]] && ok "MongoDB: marcador ${want/sim/presente}" || bad "MongoDB: marcador (esperado $want, obtido $got)"
  [[ "$(ch "SELECT count() FROM default.backup_smoke WHERE v = '$RUN'" | tail -1)" == 1 ]] && got=sim || got=nao
  [[ "$got" == "$want" ]] && ok "ClickHouse: marcador ${want/sim/presente}" || bad "ClickHouse: marcador (esperado $want, obtido $got)"
  minio "cat local/langfuse/backup-smoke/$RUN.txt" | grep -q "$RUN" && got=sim || got=nao
  [[ "$got" == "$want" ]] && ok "MinIO: marcador ${want/sim/presente}" || bad "MinIO: marcador (esperado $want, obtido $got)"
  docker run --rm -v "$UPLOADS_VOL:/v:ro" --entrypoint sh "$HELPER_IMAGE" -c "test -f /v/backup-smoke-$RUN.txt" && got=sim || got=nao
  [[ "$got" == "$want" ]] && ok "volume librechat-uploads: marcador ${want/sim/presente}" || bad "volume: marcador (esperado $want, obtido $got)"
}
cleanup() { marker_clear >/dev/null 2>&1; rm -rf "$DEST"; }
trap cleanup EXIT

echo "== Marcadores"
marker_set
marker_check sim

echo "== Backup"
if scripts/backup.sh >"$DEST/backup.log" 2>&1; then ok "backup.sh terminou com sucesso"; else bad "backup.sh falhou"; tail -20 "$DEST/backup.log"; exit 1; fi
B="$(readlink -f "$DEST/latest")"
for f in MANIFEST SHA256SUMS postgres-globals.sql mongodb.archive.gz env config.tar.gz volume-caddy-data.tar.gz; do
  [[ -s "$B/$f" ]] && ok "arquivo $f" || bad "arquivo $f ausente ou vazio"
done
ls "$B"/postgres-*.dump >/dev/null 2>&1 && ok "dumps do PostgreSQL: $(ls "$B"/postgres-*.dump | xargs -n1 basename | tr '\n' ' ')" || bad "sem dumps do PostgreSQL"
( cd "$B" && sha256sum -c --quiet SHA256SUMS ) && ok "SHA256SUMS confere" || bad "SHA256SUMS não confere"
[[ "$(stat -c %a "$B/env")" == 600 ]] && ok "env do backup com permissão 600" || bad "permissão do env: $(stat -c %a "$B/env")"
[[ "$(stat -c %a "$DEST")" == 700 ]] && ok "pasta de backups com permissão 700" || bad "permissão da pasta: $(stat -c %a "$DEST")"

echo "== Perda dos dados e restauração"
marker_clear
marker_check nao
if scripts/restore.sh "$B" --yes >"$DEST/restore.log" 2>&1; then ok "restore.sh terminou com sucesso"; else bad "restore.sh falhou"; tail -30 "$DEST/restore.log"; fi
marker_check sim

echo "== Trilha de auditoria"
scripts/audit-access-verify.sh >/dev/null 2>&1 && ok "cadeia de hashes íntegra após a restauração" || bad "cadeia da trilha de auditoria NÃO confere"
scripts/healthcheck.sh >/dev/null 2>&1 && ok "healthcheck verde após a restauração" || bad "healthcheck com falhas"

echo
echo "Resultado: $PASS ok, $FAIL falha(s)"
[[ "$FAIL" == 0 ]]
