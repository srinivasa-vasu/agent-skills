#!/usr/bin/env bash
# Collect a schema-review bundle from a live YugabyteDB cluster or PostgreSQL server. Read-only.
#
#   collect.sh -h <host> -d <db> [-U user] [-p port] [-o bundle_dir]
#              [--nodes h1,h2,h3] [--values-mode lowcard|none|all] [--stmt-limit N] [--no-sizes]
#              [--schema-dump] [--endpoint]
#              [--sslrootcert root.crt] [--sslmode verify-full|verify-ca|require]
#              [--sslcert client.crt --sslkey client.key] [--web-https]
#
# The engine is detected on connect (YugabyteDB: yb_servers() exists). Port defaults to $PGPORT,
# else 5433; pass -p 5432 for a default PostgreSQL install.
#
# Produces:
#   bundle/stats.json        export-stats.sql against <host>: catalog, pg_stats, sizes, extensions,
#                            settings, object counts, data types, sequences (+ tablets on YugabyteDB)
#   bundle/usage/<node>.json export-usage.sql against every node: index/table usage, pg_stat_statements
#                            (complete by default), pg_stat_database, pg_statio, activity snapshot
#   bundle/schema.sql        only with --schema-dump: ysql_dump --schema-only --include-yb-metadata
#                            (YugabyteDB) or pg_dump --schema-only (PostgreSQL). The analyzer works
#                            from stats.json; the dump is for reading DDL and replay.
#   bundle/statements/<node>.json  tserver :13000/statements (YugabyteDB, only with --endpoint)
#
# Nodes: YugabyteDB defaults to yb_servers() (counters are per tserver: every node is needed);
#   pass --nodes when those addresses aren't reachable from here. PostgreSQL uses <host>; add read
#   replicas with --nodes primary,replica1,... when they serve queries (their counters are separate).
# --stmt-limit N keeps the top N statements by calls plus the top N by total time (default: all).
# --no-sizes skips table/index/database sizes (slow on schemas with very many tables on YugabyteDB).
# TLS: --sslrootcert sets the CA used to verify the server (sslmode defaults to verify-ca when a
#   root cert is given: it checks the chain but not the hostname, which suits IP-addressed nodes;
#   use --sslmode verify-full when node names match the certificate). --sslcert/--sslkey add a
#   client certificate. libpq env vars (PGSSLMODE, PGSSLROOTCERT, ...) are honored too.
# Password: PGPASSWORD or a ~/.pgpass entry (one per node avoids repeated prompts).
# Use a read-only role (pg_read_all_stats lets it see every session and statement); the scripts
# also set default_transaction_read_only.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HOST="" DB="yugabyte" USER_="${PGUSER:-yugabyte}" PORT="${PGPORT:-5433}" OUT="bundle-$(date +%Y%m%d-%H%M%S)"
NODES="" VALUES_MODE="lowcard" STMT_LIMIT=0 SIZES=on DUMP=0 ENDPOINT=0 WEB_PORT=13000
SSLMODE="${PGSSLMODE:-}" SSLROOTCERT="${PGSSLROOTCERT:-}" SSLCERT="${PGSSLCERT:-}" SSLKEY="${PGSSLKEY:-}" WEB_HTTPS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h) HOST="$2"; shift 2 ;;
    -d) DB="$2"; shift 2 ;;
    -U) USER_="$2"; shift 2 ;;
    -p) PORT="$2"; shift 2 ;;
    -o) OUT="$2"; shift 2 ;;
    --nodes) NODES="$2"; shift 2 ;;
    --values-mode) VALUES_MODE="$2"; shift 2 ;;
    --stmt-limit) STMT_LIMIT="$2"; shift 2 ;;
    --no-sizes) SIZES=off; shift ;;
    --schema-dump) DUMP=1; shift ;;
    --no-dump) DUMP=0; shift ;;          # the default; accepted for compatibility
    --endpoint) ENDPOINT=1; shift ;;
    --web-port) WEB_PORT="$2"; shift 2 ;;
    --sslmode) SSLMODE="$2"; shift 2 ;;
    --sslrootcert) SSLROOTCERT="$2"; shift 2 ;;
    --sslcert) SSLCERT="$2"; shift 2 ;;
    --sslkey) SSLKEY="$2"; shift 2 ;;
    --web-https) WEB_HTTPS=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$HOST" ]] || { sed -n '2,34p' "$0"; exit 2; }
[[ "$STMT_LIMIT" =~ ^[0-9]+$ ]] || { echo "--stmt-limit takes a number (0 = all)" >&2; exit 2; }

YSQLSH="${YSQLSH:-$(command -v ysqlsh || command -v psql || true)}"
[[ -n "$YSQLSH" ]] || { echo "ysqlsh/psql not found; set YSQLSH=/path/to/ysqlsh" >&2; exit 1; }

# TLS settings travel as libpq env vars, so ysqlsh/psql and the dump tools all pick them up
for f in "$SSLROOTCERT" "$SSLCERT" "$SSLKEY"; do
  [[ -z "$f" || -r "$f" ]] || { echo "cannot read certificate/key file: $f" >&2; exit 1; }
done
if [[ -n "$SSLROOTCERT" ]]; then
  SSLMODE="${SSLMODE:-verify-ca}"
  export PGSSLROOTCERT="$SSLROOTCERT"
fi
[[ -n "$SSLMODE" ]] && export PGSSLMODE="$SSLMODE"
[[ -n "$SSLCERT" ]] && export PGSSLCERT="$SSLCERT"
[[ -n "$SSLKEY" ]] && export PGSSLKEY="$SSLKEY"
CURL_TLS=()
WEB_SCHEME=http
if [[ $WEB_HTTPS -eq 1 ]]; then
  WEB_SCHEME=https
  [[ -n "$SSLROOTCERT" ]] && CURL_TLS=(--cacert "$SSLROOTCERT")
fi

sql() { "$YSQLSH" -X -q -v ON_ERROR_STOP=1 -h "$1" -p "$PORT" -U "$USER_" -d "$DB" "${@:2}"; }

ENGINE="$(sql "$HOST" -At -c "SELECT CASE WHEN to_regproc('yb_servers') IS NULL THEN 'postgresql' ELSE 'yugabytedb' END")"
mkdir -p "$OUT/usage"
echo "bundle: $OUT ($ENGINE)"
[[ -n "$SSLMODE" ]] && echo "tls: sslmode=$SSLMODE${SSLROOTCERT:+ sslrootcert=$SSLROOTCERT}${SSLCERT:+ client cert}"

if [[ $DUMP -eq 1 ]]; then
  if [[ "$ENGINE" == yugabytedb ]]; then
    DUMP_BIN="${YSQL_DUMP:-$(command -v ysql_dump || true)}"; DUMP_ARGS=(--schema-only --include-yb-metadata)
  else
    DUMP_BIN="${PG_DUMP:-$(command -v pg_dump || true)}"; DUMP_ARGS=(--schema-only)
  fi
  if [[ -n "$DUMP_BIN" ]]; then
    echo "• schema.sql ($(basename "$DUMP_BIN") ${DUMP_ARGS[*]})"
    "$DUMP_BIN" -h "$HOST" -p "$PORT" -U "$USER_" -d "$DB" "${DUMP_ARGS[@]}" -f "$OUT/schema.sql"
  else
    echo "• $( [[ "$ENGINE" == yugabytedb ]] && echo ysql_dump || echo pg_dump ) not found: skipping schema.sql" \
         "(set $( [[ "$ENGINE" == yugabytedb ]] && echo YSQL_DUMP || echo PG_DUMP )=/path/to/it)" >&2
  fi
fi

echo "• stats.json (values_mode=$VALUES_MODE, sizes=$SIZES)"
sql "$HOST" -v values_mode="$VALUES_MODE" -v sizes="$SIZES" -f "$HERE/export-stats.sql" -o "$OUT/stats.json"

if [[ -z "$NODES" ]]; then
  if [[ "$ENGINE" == yugabytedb ]]; then
    NODES="$(sql "$HOST" -At -c "SELECT string_agg(host, ',' ORDER BY host) FROM yb_servers()")"
  else
    NODES="$HOST"
  fi
fi
IFS=',' read -r -a NODE_LIST <<< "$NODES"
echo "• usage from ${#NODE_LIST[@]} node(s): $NODES (statements: $( [[ $STMT_LIMIT -eq 0 ]] && echo all || echo "top $STMT_LIMIT by calls and by time"))"
failed=0
for n in "${NODE_LIST[@]}"; do
  if sql "$n" -v stmt_limit="$STMT_LIMIT" -f "$HERE/export-usage.sql" -o "$OUT/usage/$n.json" 2> "$OUT/usage/$n.err"; then
    rm -f "$OUT/usage/$n.err"
  else
    echo "  ! $n failed (see usage/$n.err); unused-index findings will be informational" >&2
    rm -f "$OUT/usage/$n.json"; failed=$((failed + 1))
  fi
  if [[ $ENDPOINT -eq 1 && "$ENGINE" == yugabytedb ]]; then
    mkdir -p "$OUT/statements"
    curl -sf --max-time 30 ${CURL_TLS[@]+"${CURL_TLS[@]}"} "$WEB_SCHEME://$n:$WEB_PORT/statements" \
      -o "$OUT/statements/$n.json" || echo "  ! $WEB_SCHEME://$n:$WEB_PORT/statements not reachable" >&2
  fi
done
[[ $ENDPOINT -eq 1 && "$ENGINE" != yugabytedb ]] && echo "  (--endpoint is YugabyteDB only: skipped)" >&2

cat <<EOF
done ($failed node(s) failed).
next:  python3 $HERE/analyze.py $OUT
Review $OUT/stats.json and usage/ before sharing them outside the customer's environment.
EOF
