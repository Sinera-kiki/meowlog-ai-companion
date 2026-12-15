#!/usr/bin/env bash
set -euo pipefail
cd /opt/meowlog
BACKUP_DIR=/var/backups/meowlog
STAMP=$(date +%Y%m%d-%H%M%S)
TEMP_FILE="$BACKUP_DIR/meowlog-$STAMP.tmp"
FINAL_FILE="$BACKUP_DIR/meowlog-$STAMP.dump"
install -d -m 0700 "$BACKUP_DIR"
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' > "$TEMP_FILE"
test -s "$TEMP_FILE"
mv "$TEMP_FILE" "$FINAL_FILE"
chmod 600 "$FINAL_FILE"
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'meowlog-*.dump' -mtime +7 -delete
printf "backup_created=%s\n" "$FINAL_FILE"
