# Review Mode: Reviewing an Existing Schema

Use this when the user wants an existing YugabyteDB database reviewed, either **live** (you can
connect) or **offline** (the customer sends files). Both paths produce the same bundle and run the
same analyzer, so findings are identical and repeatable.

```
live:     collect.sh ──┐
offline:  customer ────┴──> bundle/ ──> analyze.py ──> findings.json ──> render.py ──> report.html
                                                          ▲                          changes-{minimal,ideal}.sql
                                                          └── you triage ────────────  rollback-{minimal,ideal}.sql
                                                              (status, review_note, edited SQL)
```

---

## Safety Rules (live mode)

- Connect with a **read-only role**. The export scripts also set `default_transaction_read_only`
  and a `statement_timeout`.
- **Never execute DDL** (CREATE/DROP/ALTER INDEX, ALTER TABLE). Recommendations go to
  the change sets (`changes-minimal.sql` / `changes-ideal.sql`, each with its rollback) for the
  customer to run after review.
- **Never run `ANALYZE` without asking.** It's a write and can be heavy on big tables.
- **No `EXPLAIN ANALYZE` on production without consent.** It executes the query. Plain `EXPLAIN` is fine.
- Export scripts never read table rows. `pg_stats` sample values are limited (see `values_mode`);
  remind the customer to review `stats.json` before sending it out.

---

## The Bundle

| File | Produced by | Needed for | Evidence level |
|---|---|---|---|
| `stats.json` | `scripts/export-stats.sql` (one node) | **required**: catalog, sharding, pg_stats, tablets (YugabyteDB), plus the environment: table/index/database sizes, extensions, all settings, object counts, column types, sequences with their last value | `schema`, `stats` |
| `usage/<node>.json` | `scripts/export-usage.sql` (**every** node) | unused indexes; the complete `pg_stat_statements` (with DocDB metrics on YugabyteDB 2025.1+); the full `pg_stat_user_tables` / `pg_stat_user_indexes` / `pg_statio_user_tables`, `pg_stat_database`, and an aggregated `pg_stat_activity` snapshot | `workload` |
| `statements/*.json` | tserver `:13000/statements` per node, or a consolidated file | workload checks when `usage/` has no statements | `workload` |
| `schema.sql` | optional (`collect.sh --schema-dump`): `ysql_dump --schema-only --include-yb-metadata`, or `pg_dump --schema-only` for PostgreSQL | reading DDL, replay; the analyzer's input when there is no `stats.json` (schema-only review) | `schema` |

**Evidence levels** in every finding:
- **schema**: derived from DDL alone. A candidate, it needs confirmation.
- **stats**: backed by `pg_stats` / row counts. Likely.
- **workload**: backed by statements or usage counters. Confirmed by real traffic.

**Per-node data.** `pg_stat_user_indexes`, `pg_stat_user_tables`, `pg_stat_statements`,
`pg_stat_database` and `pg_stat_activity` are kept per tserver. Usage from one node can call an index "unused" that another node scans all day.
The analyzer downgrades unused-index findings to `info` unless every node is present.

### Collecting

Live, from any machine that can reach the cluster or server. `collect.sh` detects the engine
(YugabyteDB or PostgreSQL) on connect:

```bash
scripts/collect.sh -h <host> -d <db> -U <readonly_user> -o bundle          # YugabyteDB (port 5433)
scripts/collect.sh -h <host> -p 5432 -d <db> -U <readonly_user> -o bundle  # PostgreSQL
#   --schema-dump        also write schema.sql (off by default: the analyzer works from stats.json)
#   --stmt-limit N       keep the top N statements by calls plus the top N by total time
#                        (default: every statement in pg_stat_statements)
#   --no-sizes           skip table/index/database sizes (slow on very large YugabyteDB schemas)
#   --nodes h1,h2,h3     YugabyteDB: when yb_servers() addresses aren't reachable from here;
#                        PostgreSQL: the primary plus read replicas that serve queries
#   --values-mode none   export no pg_stats sample values at all
#   --endpoint           YugabyteDB: also fetch http://<node>:13000/statements
#   --sslrootcert ca.crt TLS: verify the server against this CA (sslmode defaults to verify-ca)
#   --sslmode verify-full  when node host names match the certificate
#   --sslcert/--sslkey   client certificate authentication
#   --web-https          fetch :13000/statements over https (uses --sslrootcert as the CA)
```

For TLS-enabled clusters (yugabyted `--secure`, YBA "encryption in transit"), pass the cluster's
root CA, e.g. `--sslrootcert <base_dir>/certs/ca.crt` for yugabyted. The same settings are
exported as `PGSSLMODE` / `PGSSLROOTCERT` / `PGSSLCERT` / `PGSSLKEY`, so the dump tool and every
`ysqlsh` / `psql` call use them. Grant the role `pg_read_all_stats` (YugabyteDB and PostgreSQL 10+)
so it sees every session's statements and activity, not only its own. Hand-run commands take the same env vars or a connection string:
`ysqlsh "host=<h> dbname=<db> sslmode=verify-ca sslrootcert=ca.crt" -f export-stats.sql ...`

Or by hand (what to send a customer):

```bash
ysqlsh -h <host> -d <db> -X -q -f export-stats.sql -o stats.json
for n in <every tserver>; do
  ysqlsh -h $n -d <db> -X -q -f export-usage.sql -o usage/$n.json
done
ysql_dump -h <host> -d <db> --schema-only --include-yb-metadata -f schema.sql   # optional
```

The same two SQL files run on PostgreSQL with `psql` (`-v sizes=off` and `-v stmt_limit=N` work
there too); see [PostgreSQL source](#postgresql-source).

`values_mode` (export-stats.sql, `-v values_mode=...`):
- `lowcard` (default): sample values only for columns whose MCV list covers every value (≤ 64
  values, e.g. status/enum). Needed to generate `SPLIT AT VALUES`.
- `none`: no sample values.
- `all`: every column's MCVs (may contain customer data).

`histogram_bounds` are never exported, and table rows are never read. Sizes come from the size
functions: on YugabyteDB they are tablet-leader estimates (`pg_database_size` isn't supported there,
so the report sums table and index sizes), colocated tables report none, and older releases may not
support them at all; a size section that fails is left empty and the export continues.

### PostgreSQL source

Point the same collector at PostgreSQL (for example before a migration) to see how the schema will
behave on YugabyteDB. The workload and statistics are the source's, which is what makes this more
useful than reviewing a bare `pg_dump`:

- `export-stats.sql` and `export-usage.sql` run unchanged on PostgreSQL; the YugabyteDB-only parts
  (tablets, `yb_servers()`) are skipped and `stats.json` records `"engine": "postgresql"`.
- The analyzer reads each B-tree index as YugabyteDB will create it from the same DDL: the first key
  column HASH unless the DDL orders it (`DESC`; the catalog can't tell an explicit `ASC` from the
  default), the rest range. If the target runs with `yb_use_hash_splitting_by_default = off`, pass
  `--range-default` and every key is read as range. The bundle warnings state the assumption.
- Tablet-count checks are skipped (no tablets yet); everything driven by statistics and statements
  works as on YugabyteDB.
- The change sets are YugabyteDB DDL: apply them on the target after migrating the schema, or fold
  them into the migrated DDL. Their `prepare` phase (`ANALYZE`) belongs on the target too.

### Statements file formats accepted

The analyzer reads any of these, in `statements/*.json` or a single `statements.json`:

- Raw tserver `:13000/statements` output: `{"ysql": {"queries": [ {...}, ... ]}, "ycql": ...}`
  (YCQL rows are ignored), one file per node or one already consolidated across nodes.
- `{"statements": [ {...}, ... ]}`.
- A JSON array of `pg_stat_statements` rows (e.g. `SELECT jsonb_agg(to_jsonb(s)) FROM pg_stat_statements s`).
- A **consolidated** file: a JSON array (or `{"statements": [...]}`) where each object has:

  | field | required | notes |
  |---|---|---|
  | `query` | yes | normalized text |
  | `calls` | yes | |
  | `total_exec_time` or `total_time` | yes | ms. PG15-based releases use `total_exec_time`, PG11-based `total_time` |
  | `rows` | recommended | |
  | `queryid` / `query_id` | recommended | merge key |
  | `dbid`, `userid` | recommended | merge key; `dbid` filters other databases |
  | `docdb_rows_scanned`, `docdb_read_rpcs`, `docdb_seeks` | optional | from `pg_stat_statements` on 2025.1+ |

Rows are merged on `(dbid, userid, queryid)` and counters summed. If the file is already
consolidated across nodes, ship it as the only statements file so nothing is double-counted. When
`usage/*.json` contains statements, statements files are ignored for the same reason.

When `dbid` is unknown (schema-only review), rows are filtered on `datname` instead: by default the
database `stats.json` was exported from, or the name given with `--database`. A schema-only review
of a file spanning several databases warns with the per-database row counts; rerun with
`--database NAME` so other databases' queries are not attributed to this schema.

### Schema-only review (only `schema.sql`)

When the customer can only share the DDL, point the analyzer at it. No database or cluster is
needed: `scripts/schema_sql.py` parses the file into the same catalog `export-stats.sql` produces.

```bash
python3 scripts/analyze.py schema.sql                   # writes review/ next to schema.sql
python3 scripts/analyze.py bundle/                      # a bundle with schema.sql and no stats.json
python3 scripts/analyze.py schema.sql --range-default   # override: keys without HASH/ASC are range (see below)
```

- **Best input:** `ysql_dump --schema-only --include-yb-metadata`. It spells out HASH/ASC/DESC,
  SPLIT clauses and colocation, so the review matches the live catalog. Tested: parsed dumps gave
  the same findings and the same change sets as the live catalog of the same schema.
- **Hand-written DDL / migration scripts** also work: inline `PRIMARY KEY` / `UNIQUE` /
  `REFERENCES`, `SERIAL`, `SET search_path`, enums and domains. Keys without HASH/ASC get
  YugabyteDB's default: first key column HASH, the rest ASC. If the cluster runs with
  `yb_use_hash_splitting_by_default = off` (e.g. Enhanced PostgreSQL Compatibility), pass
  `--range-default`. The report warns how many keys were assumed. Colocation and tablet counts are
  only known where the DDL states them.
- **What's lost without stats:** cardinality, NULL and skew checks (booleans and enums are still
  caught from their types; HASH-led `smallint` keys become low-confidence candidates), row counts,
  unused indexes and workload evidence. The report adds a `schema-only` info finding.
- Views, functions, materialized views (and their indexes), grants and comments are skipped and
  counted in the bundle warnings.

**Higher fidelity: load into a scratch cluster.** When exact catalog details matter (expression
types, operator classes, collations), or the DDL relies on extensions or features the parser
doesn't model, load the file into an empty database and export from there:

```bash
yugabyted start --base_dir=/tmp/yb-review
ysqlsh -c "CREATE DATABASE review"            # use WITH COLOCATION = true if the source DB is colocated
ysqlsh -d review -v ON_ERROR_STOP=1 -f schema.sql
ysqlsh -d review -X -q -f scripts/export-stats.sql -o bundle/stats.json
```

Use the same YugabyteDB major version as the source.

---

## Running the Analyzer

```bash
python3 scripts/analyze.py bundle            # writes bundle/review/: findings.json, report.html,
                                             #   changes-{minimal,ideal}.sql, rollback-{minimal,ideal}.sql
python3 scripts/analyze.py bundle --format md   # report.md instead of report.html
python3 scripts/analyze.py bundle --out out/
```

Stdlib only (Python 3.8+). It never connects to a database. The report is `report.html` by default: one self-contained file (no external CSS/JS), with severity filters, collapsible SQL and collapsible finding groups (groups with more than 10 findings start collapsed; a collapsed group is listed once, in the findings table, and its cards appear below when expanded; Expand all / Collapse all at the top; finding ids anywhere in the report link to their card, and links and the browser's find-in-page open a collapsed group), that can be emailed as is. An "Environment" section (collapsed) summarizes the server: engine,
database size, largest tables, object counts, column types, extensions and connections at collection
time. `--format md` writes `report.md`; `render.py` takes the same option. Run it with `python3 -I` when the
bundle came from outside.

For a quick live check without a bundle, run the standalone queries in `scripts/checks/`:
- `hash_on_range_type.sql`: HASH key columns of a date/time type (PKs, domains, expressions included)
- `redundant_indexes.sql`: same logic as the analyzer's redundant-index rule

---

## Your Job After the Analyzer Runs

The analyzer is deterministic. Your value is judgment. With the report / `findings.json`:

1. **Check the bundle warnings first.** Missing nodes, schema-only, other databases, `values_mode=all`.
   State what the review could and couldn't see.
2. **Triage each finding** against the reference it cites. Drop or downgrade false positives the
   rules can't judge. For example: a "redundant" index named in a hint; an intentional
   `(a, b) HASH` for a huge-tenant table; a HASH timestamp only used for exact-match lookups.
3. **Prioritize by workload.** A medium finding on a table in the top-5 statements outranks a high
   finding on an empty table. Use `calls`, `total_time_ms` and `docdb_rows_scanned` vs `rows`.
4. **Read the relevant statements** for the top findings and check the access path the fix needs.
   For example, a range-converted index must still serve the existing equality lookups, and the
   reorder in low-cardinality Option 1 only helps if queries filter on the new leading column.
5. **Collect the questions** (the report lists them) and ask the customer instead of guessing.
6. **Record your triage in `findings.json`, then re-render** so the SQL matches the report:
   - `"status": "rejected"` + `"review_note": "why"` for false positives or changes the customer
     declines. Rejected findings move to a "Rejected in review" section and leave both change sets.
   - `"profile": "ideal"` keeps a finding out of the minimal set; `"profile": "minimal"` makes the
     ideal set use its minimal variant too (e.g. accept a hot spot the customer can live with).
   - `"status": "accepted"` for confirmed ones (`render.py --accepted-only` emits only these).
   - Edit an action's `"sql"` (and its `"rollback"`) to adjust a change: bucket count, INCLUDE
     columns, split points. To turn a manual item into a real change, set its `"phase"`.
   - Then: `python3 scripts/render.py bundle/review/findings.json`.
   Never hand-edit a `changes-*.sql` file alone: the next render overwrites it, and it drifts from
   the report.
7. **Write the customer report**: summary, top 3–5 changes with impact and risk, the questions,
   the rollout plan below. The report already lists each finding's changes and their phase.

### The generated SQL

The (triaged) report's changes come as **two change sets**; the customer runs one of them:

| Set | Files | What it does |
|---|---|---|
| minimal | `changes-minimal.sql`, `rollback-minimal.sql` | Fixes access paths and waste: missing and redundant indexes, HASH on range-queried columns (→ plain `col DESC`), statistics, partial-index fixes, primary-key reshapes (rewrites included). Write hot spots of range keys stay as they are: a monotonic range index keeps its one write tail. |
| ideal | `changes-ideal.sql`, `rollback-ideal.sql` | The same, plus removing write hot spots: A1 bucket prefixes on monotonic range keys and on HASH→range time columns, HASHing a monotonic primary key. (A low-cardinality HASH key gets its bucket inside each value in both sets: that index is rebuilt either way.) |

Most findings are the same in both sets. Where they differ, the report shows both variants side by
side with what each one costs; `findings.json` tags those actions with `"profile"` and explains them
in `data.profiles`. The analyzer runs the rules once per set and merges them, so each set is
deduplicated on its own (no index ends up covered by another, in either set), and each rollback
undoes exactly its own set.

Each file runs **one phase per invocation**. Without `-v phase=...` it does nothing:

```bash
F=changes-minimal.sql                       # or changes-ideal.sql
ysqlsh -d <db> -v phase=prepare -f $F       # ANALYZE tables without statistics
ysqlsh -d <db> -v phase=create  -f $F       # FK indexes, replacement indexes (built online)
ysqlsh -d <db> -v phase=workload -f $F      # indexes proposed from statement text (built online)
#   ... verify plans and latency ...
ysqlsh -d <db> -v phase=drop    -f $F       # drop redundant indexes; swap replacements in
ysqlsh -d <db> -v phase=rewrite -f $F       # PK / column-type changes: full table rewrites,
                                            # maintenance window, writes stopped (#19860)
```

Moving from minimal to ideal later works the same way: the ideal set's rebuilds are built as
`<name>_new` and swapped in, so running it after the minimal set replaces the minimal variants.

- **Replacements keep the original name.** A replacement index is built as `<name>_new` in
  `create`. In `drop`, the old index is dropped and the new one renamed, so hints and dashboards
  keep working. The swap only runs while `<name>_new` exists, so re-running a phase is safe.
- **New index names are unique.** New indexes are named `<table>_<cols>_idx`. Each name is
  checked against the table's existing indexes and every other name proposed in the same run. A
  name over 63 bytes is cut and gets a 6-character hash of the full column list, so two proposals
  that differ only past the cut still get different names. Manual option A/B rebuilds of one
  index share `<name>_new` on purpose: you run only one of them.
- **Overlaps are resolved.** A replacement of an index that is dropped as redundant is skipped. An
  index that covers a dropped one is flagged if another finding changes or drops it.
- **Workload indexes are runnable, not commented out.** The indexes the statement checks propose
  have their own `workload` phase, with a checklist at its top and, under each index, the statements
  it serves (calls, mean time). Check each with `EXPLAIN (ANALYZE, DIST)` first; skip one by setting
  its finding's `status` to `rejected` and re-rendering, not by editing the `.sql` files.
- **Manual decisions** (choices, unique-index reshapes, unused-index drops, range-tail options,
  templates with `<placeholders>`) are written commented out at the end, each with the questions to
  answer (`decide:`) before running it by hand.
- **Inside each phase, changes run most severe first** (high → medium → low), under a `-- ---- high`
  / `medium` / `low` divider, also after triage edits reorder `findings.json`. Phases themselves keep
  their order: replacements are swapped in only after they are built, and rewrites run last.
- Each rollback file undoes its own set's phases in reverse (`rewrite` → `drop` → `workload` → `create`). Recreated indexes
  come from `pg_get_indexdef`, which omits `SPLIT AT` clauses: re-add them from `schema.sql`.
- Every phase is safe to re-run. Index statements use `IF [NOT] EXISTS`. A primary-key change
  (a full table rewrite) runs only while the current key differs from its target (checked with
  `pg_get_indexdef`; the file echoes "skipped" otherwise), so re-running the rewrite phase, or
  running the ideal set after the minimal one, doesn't rewrite a table twice. YSQL has no
  `DROP INDEX CONCURRENTLY`; plain `CREATE INDEX` already builds online outside a transaction block.

### Rule catalog

| Rule | Evidence | Reference |
|---|---|---|
| `no-primary-key` | schema | [primary-keys.md](primary-keys.md) |
| `invalid-index` | schema | [index-design.md](index-design.md) |
| `hash-on-range-type` | schema → workload when range filters/ORDER BY on the column are seen. A leading HASH date/time column becomes a range column: `(col DESC)` in the minimal set, with an A1 bucket prefix on the primary key's hash in the ideal set; behind other HASH columns it moves to the range part (same in both). A HASH PK keeps its key and gets a secondary range index; reshaping the PK itself is a manual option | [hotspots.md](hotspots.md), [sharding.md](sharding.md) |
| `monotonic-range-key` | schema (identity, sequence, `now()` default, or timestamp-like name) → workload with write rates: severity from the table's insert rate (inserts + updates for a modified/updated-time column): ≥ 100 rows/s high, ≥ 1 medium, below that low, and then no change in either set (one tablet leader absorbs the tail). Minimal set: no change (the write tail is accepted). Ideal set: A1 bucket prefix rebuild `((yb_hash_code(<pk>) % N) ASC, col …) SPLIT AT VALUES ((1), …)`, hashing the primary key (a unique index hashes the column, its own key), or HASH for a primary key (table rewrite) | [hotspots.md](hotspots.md) |
| `low-cardinality-hash` | stats (n_distinct ≤ 64) or schema (boolean/enum); a HASH-led `smallint` without stats is a low-confidence candidate. Not raised when the HASH columns are the whole key of the PK or a unique index (one hash value per row), when the estimated distinct count is at least half the rows (unique in practice), or for tables under 1,000 rows. Replacement: `(col ASC)` + `SPLIT AT VALUES`. When the next key column grows with inserts (monotonic, or any timestamp such as a deadline, with a confirm question), the replacement adds an A1 bucket on the primary key inside each value, in both change sets (the index is rebuilt either way): `(flag ASC, (yb_hash_code(id) % 3) ASC, ts ASC)`. The primary key differs per row; a timestamp repeats for rows inserted in one transaction. A unique index, or a table without a plain primary key, hashes the timestamp instead. No `SPLIT AT VALUES`: auto-split divides the index at the (value, bucket) boundaries, after which each bucket's writes go to their own tablet. The no-bucket variant stays as a manual alternative | [low-cardinality.md](low-cardinality.md) |
| `null-heavy-hash`, `skewed-hash` | stats (null_frac, MCV freq) | [partial-indexes.md](partial-indexes.md) |
| `range-hot-tails` | schema/stats: low-cardinality or skewed (one value ≥ 30% of rows) leading range column followed by a monotonic column (identity, sequence, `now()` default, or a created/modified/updated/`_date` name, snake_case or camelCase), or by a range PK suffix. With write rates, severity follows them like `monotonic-range-key`, and below 1 row/s no options are offered. Manual options: a bucket on the primary key inside each value, dropping the monotonic column, or (skewed) HASH on the leading column | [low-cardinality.md](low-cardinality.md) |
| `range-single-tablet` | stats: range-sharded, 1 tablet, ≥ 100k rows. Offers a pre-split rebuild (`SPLIT AT VALUES`) and swap, or `yb-admin split_tablet` for a PK / unique index. When the stats can't give the split points, it includes a query that computes them, plus a rebuild template | [low-cardinality.md](low-cardinality.md) |
| `partial-keyed-on-predicate` | schema (stats: `null_frac` for `IS NULL`). The predicate pins the leading key column to one value (`= const`, `IS NULL`/`TRUE`/`FALSE`; not `= ANY (...)` or under OR). With more key columns: the rebuild drops the pinned ones, or the index is dropped when another index already serves that key. Key only the pinned column: option A drops it (first choice for soft-delete columns or when most rows match), option B re-keys it on the primary key (same rows, spread across tablets; first choice for a minority set like open rows), option C (`IS NULL` only) indexes `col IS NOT NULL` instead. Other sharding rules skip these indexes, so each gets one finding | [partial-indexes.md](partial-indexes.md) |
| `partial-index-parameterized` | workload, **low confidence** (see limits) | [partial-indexes.md](partial-indexes.md) |
| `redundant-index` | schema. States what the drop frees (size) and the table's write rate; high when the table takes ≥ 100 writes/s | [index-design.md](index-design.md#redundant-indexes) |
| `pk-range-twin` | schema → workload: a secondary index on exactly the PK columns, range-sharded where the PK is HASH (`(tenant_id, id) HASH` PK + `(tenant_id ASC, id ASC)` index). Every row is written twice. If every statement on those columns binds the full key, drop the index (`drop`). Otherwise reshape the PK and drop the index (`rewrite`, full table rewrite): the leading column is decided like any proposal (stats, then existing indexes other than these twins): low-cardinality → `(tenant_id ASC, id ASC)`, high-cardinality → `(tenant_id HASH, id ASC)`, which serves both access paths. Other indexes the new PK covers are dropped with it; an index dropped as redundant *because of the twin* keeps its drop only if the new PK covers it too. Manual when FKs reference the PK, the table is partitioned, or another finding also reshapes that PK. Notes a per-tenant insert tail when the second column is monotonic | [index-design.md](index-design.md#redundant-indexes) |
| `unused-index` | workload (per table; `info` unless all nodes collected). Lists each index's size and the table's write rate | [index-design.md](index-design.md) |
| `table-full-scans` | workload, PostgreSQL counters (`seq_scan`, `seq_tup_read`; YugabyteDB doesn't maintain them, `scan-heavy-statement` covers it there): ≥ 50 full scans averaging ≥ 1,000 rows, on a table of ≥ 1,000 rows. Links to the statement findings on that table that propose an index; works without statements too | [index-design.md](index-design.md) |
| `fk-without-index`, `fk-type-mismatch` | schema/stats | [foreign-keys.md](foreign-keys.md) |
| `int-sequence` | schema → stats with the sequence's last value: ≥ 80% of the type's range used is high, ≥ 50% medium; with the table's insert rate, the days left (under a year: high) | [hotspots.md](hotspots.md) |
| `multi-column-gin` | schema | [index-design.md](index-design.md) |
| `scan-heavy-statement` | workload (`docdb_rows_scanned` ≥ 50× rows returned and ≥ 100 per call). Shows the statement. Links to the statement finding that proposes the fix; otherwise says why it reads that much: a small table (low severity, no change), what the best index leaves to filtering (casts, NOT IN / !=, JSON fields, OR, LIKE), IN lists ahead of ORDER BY … LIMIT, or an aggregate | [index-design.md](index-design.md) |
| `statement-no-index` | workload: a statement's equality/range conditions match no leading PK or index column (full scan). Names an index that would serve if a leading column such as `tenant_id` were added to the query. Low-cardinality filters alone get no index unless the table has ≥ 100k rows and one call would read ≤ 10% of it (1/distinct per column) | [index-design.md](index-design.md) |
| `hash-key-partly-bound` | workload: a multi-column HASH key with only some HASH columns bound by equality, and no other index serves the statement | [sharding.md](sharding.md) |
| `range-on-hash-column` | workload: range filter or `ORDER BY ... LIMIT` on a non-date/time HASH column that no index has as a range column (date/time: `hash-on-range-type`) | [sharding.md](sharding.md) |
| `statement-weak-index` | workload: the best index binds only part of the equality conditions; reported only for statements at medium cost or above | [index-design.md](index-design.md) |
| `missing-statistics`, `schema-only`, `range-default` | stats / settings | this file, [sharding.md](sharding.md) |

**Statement access checks.** The four `statement-*` / `*-hash-*` rules parse each statement's
top-level `AND`-ed conditions in `WHERE` and `JOIN ... ON` (conditions under `OR` or `NOT` are
filters, not access paths; `INSERT` is skipped) and compare them with every valid LSM index and the
PK: all HASH columns must be bound by equality, then range columns are used as a leading prefix.
Severity comes from the workload, so an unindexed lookup that costs nothing yet stays low:

| severity | when (any statement in the finding) |
|---|---|
| high | mean ≥ 100 ms over ≥ 100 calls, or ≥ 20% of all statement time with mean ≥ 10 ms |
| medium | mean ≥ 20 ms, or ≥ 5% of all statement time |
| low | otherwise; also when stats.json shows the table under 1,000 rows (a large table, ≥ 1M rows, is at least medium) |

Each finding lists its statements with calls, total and mean time and share of statement time, and a
proposed index in the runnable `workload` phase: verify it with `EXPLAIN (ANALYZE, DIST)` first. A
subquery is analysed as its own query block. A proposal is dropped (the finding points to the other
index instead) when an existing index that no change drops or replaces, another finding's change,
or a longer proposal on the same table has the same HASH columns and starts with its range columns.
Equality columns that more statements on the table filter on go first, so proposals tend to share a
leading key.

The leading column of a proposed index is HASH or range (ASC), decided in this order: a column
that increases on insert (identity, sequence, `now()` default, time-like name) is HASH; otherwise
`pg_stats` n_distinct ≤ 64 means range (a HASH key spreads a low-cardinality column over only that
many hash values, while a range index splits inside a value as it grows) and more means HASH;
without statistics, follow how existing secondary indexes lead with that column (on the table,
then anywhere in the schema), then the schema's convention (≥ 80% of ≥ 10 secondary indexes
range-led), then the column type (boolean/smallint/enum: range). The recommendation states the
reason.

Equality columns are ordered the same way for every table, so similar queries get similar keys:
columns existing indexes on the table lead with (such as `tenant_id`) first; then selective columns
before low-cardinality ones (by `pg_stats`, else by type or by a name such as `flag`, `*_status`,
`*_type`, `active`, `is_*`); then columns more of the table's statements filter on; then
single-value `=` before `IN (...)` lists; then query order. When folding duplicates, equality
columns count in any order within the key prefix: `(a, b, c)` serves `WHERE b = $1 AND a = $2`.
Because that order is free, a proposal whose equality columns contain every key column of an
existing secondary index starts with that index's key (the longest such index), so it supersedes
it: `(tenant_id, session_id)` existing + `tenant_id, region_id, session_id, status` bound →
`(tenant_id, session_id, region_id, status, ...)`, and the old index is dropped. Statements are
grouped into one proposal only when they bind the same equality columns, so a statement that binds
`user_id` instead of `session_id` gets its own index.
A proposal whose leading key columns are exactly the columns of a HASH primary key (for example
`(tenant_id ASC, account_id DESC)` for `PRIMARY KEY ((tenant_id, account_id) HASH)`) would be a range twin of
the PK: the finding reshapes the PK to that shape instead (`rewrite` phase; the PK holds every
column, so no INCLUDE is needed), unless FKs reference the PK, the table is partitioned or another
finding already changes that PK, in which case it keeps the index and says why. `hash-on-range-type`
is not raised for a PK whose date/time column an existing index already scans as a range column.
A proposal also counts as covered by a primary key another finding reshapes (the new shape, not
the old one). When a proposal fully covers an existing plain secondary index (same HASH part, the
old key a prefix, its INCLUDE columns contained), the finding drops the old index in the `drop`
phase, after the new one is built, so no access path ends up with two indexes.
A range-led index starts on one tablet and splits as it grows, and a small index can stay below the
split size threshold for a long time. So a workload index on a table with 100k rows or more is
pre-split:
- **Split points.** Leading key columns that hold one value (e.g. a single `tenant_id`) form a
  fixed prefix, and the points come from the next column, e.g. `SPLIT AT VALUES (('1', '6401'),
  ('1', '6501'))`.
- **Count and order.** There is at most one point per node beyond the first, chosen so each slice
  holds about the same share of rows (by MCV frequency; enum labels without frequencies are evenly
  spaced). Points are listed in the key's order,
  descending for a DESC column.
- **No stats values.** High-cardinality columns under `values_mode=lowcard` have none. The note
  then carries an `ntile()` query that computes the points from the data, and the `SPLIT AT`
  template to append.
- **Clause order.** `SPLIT AT` goes after `INCLUDE` and before a partial index's `WHERE`, as YSQL
  requires.
- **Time columns.** For a column that grows with inserts, splitting spreads the existing rows only.
  New rows still land on the newest tablet (see `range-hot-tails`).
- **Not split:** colocated tables (they can't be split) and partitioned parents (split each
  partition's index instead). Split points stop at the first expression key, such as a bucket.

A statement whose time is explained by one block scanning a whole table (`statement-no-index`,
`hash-key-partly-bound`) does not also raise `statement-weak-index` for its other blocks.

When every statement behind a proposal is a SELECT block that doesn't select `*`, the proposal adds
`INCLUDE` for the other columns the block reads (at most 4, never json/jsonb/bytea/xml/arrays), so
it can run as an Index Only Scan. Primary key columns count: a YSQL index entry stores the primary
key only in encoded form (`ybctid`), which the query can't read back. When a statement binds only
part of a HASH primary key but a subquery on the same table binds the rest (`UPDATE t ... WHERE id IN
(SELECT id FROM t WHERE tenant_id = $1 ...)`), the finding recommends binding it in the outer
statement instead of proposing an index.
Share of statement time is computed over the statements kept for this database, so filter
multi-database files with `--database`.

**Partitioned tables.** `pg_stats` holds a partitioned parent's statistics only after `ANALYZE`
on the parent itself (inherited stats); analyzing partitions doesn't fill them. When the parent has
none, the analyzer derives them from its partitions: distinct values = the largest per-partition
count (a lower bound for the whole table), `null_frac` weighted by rows, most common values from the
largest partition, rows = the partitions' sum. Recommendations say when a statistic came from
partitions. `missing-statistics` lists parents without inherited stats and adds `ANALYZE <parent>`
to the `prepare` phase.

**Workload rates.** Write rates (rows/s per table, all nodes summed) come from
`pg_stat_user_tables` (`n_tup_ins/upd/del`) where the server maintains them (PostgreSQL), else from
the rows `INSERT` / `UPDATE` / `DELETE` statements affected in `pg_stat_statements` (YugabyteDB keeps
the table counters at 0). They need a known window of at least an hour: since `stats_reset` for the
table counters, since `pg_stat_statements_info.stats_reset` for statements, and on YugabyteDB, which
keeps both in memory, since the server started. PostgreSQL keeps its counters across restarts, so
without a reset there is no window: run `pg_stat_reset()` and `pg_stat_statements_reset()`, let a
representative period pass, and collect. Each finding names its source and window; without rates
(the bundle warnings say why) severities stay schema-based. The report's Environment section lists
the busiest tables. Sizes order findings within a rule (largest first) and appear in drop
recommendations; a single-tablet index of 1 GB or more is medium.

### Known limits

- **Literals vs bind parameters are indistinguishable.** `pg_stat_statements` normalizes
  `status = 'active'` to `status = $1`, the same as a prepared statement. Partial-index checks
  against parameters always need confirmation from application code.
- **Query-text matching is heuristic.** Range usage is matched by table and column name; aliases,
  views and functions can hide or fake a match. The statement access checks resolve aliases and
  unqualified columns (when only one referenced table has the column), but don't see through views,
  functions, or the planner's choice of join order: a join condition counts as an equality on both
  sides.
- **`pg_stats.correlation` is not used.** Rows are stored in key order (often hash order), so a
  perfectly monotonic `created_at` shows ~0. Monotonic columns come from identity/sequence/`now()`
  defaults and names.
- **`num_tablets` can be stale.** Confirm tablet counts with `yb-admin list_tablets` before acting
  on `range-single-tablet`.
- **The scan-heavy explanation is a text heuristic.** It matches the statement against the
  catalog: the best index's reach, plus NOT IN / != / JSON / OR / LIKE found in the WHERE text.
  Confirm it with EXPLAIN (ANALYZE, DIST). The counters cover the whole statement window, so an
  index created during it still shows the earlier scans.
- **A timestamp after a low-cardinality key column is assumed to grow with inserts** (deadlines
  and due dates usually are `now()` plus an interval), so it gets a bucket inside each value. The
  finding asks to confirm; when it doesn't grow, use the no-bucket alternative.
- **Rates are averages over the window.** A batch job concentrated in an hour is diluted over a
  week-long window; a peak-hour hot spot can look quiet. Collect after a reset over a
  representative period, or read the rate as a lower bound for peaks.
- **Statement-derived write rates** count only statements that start with `INSERT INTO`, `UPDATE` or
  `DELETE FROM` (writes inside functions, or in CTEs, are missed).
- **Expression keys** get no column statistics, so only type-based checks apply.
- **Reversed indexes** (`a DESC` vs `a ASC`) are conservatively not reported as redundant.

---

## Rollout Runbook (after the review)

Offline review produces hypotheses, not proven fixes.

1. **Review with the customer.** Answer the open questions; confirm which queries matter and which
   tables will grow.
2. **Validate on staging** with representative data. For each change, compare plans for the
   affected top statements with `EXPLAIN (ANALYZE, DIST)`: rows scanned, read requests, sort
   removed. For hotspot fixes, run a write load and confirm writes spread across tablet leaders.
3. **Pick the change set** (minimal or ideal, or minimal now and ideal later) and **roll out in
   order of risk** (these are its phases):
   1. **prepare / create**: new and replacement indexes. `CREATE INDEX` builds online by default
      in YSQL (outside a transaction block); schedule large builds off-peak.
   2. **Verify** production plans pick them up.
   3. **drop**: redundant indexes, plus swapping each replacement in for the index it replaces.
      Unused-index drops stay manual until a full business cycle on every node shows no use.
      YSQL has no `DROP INDEX CONCURRENTLY` and no multi-object `DROP INDEX a, b`.
   4. **rewrite**: PK and column-type changes are full table rewrites. Do them last, in a
      maintenance window with writes stopped, or as a migration to a new table.
4. **Re-measure.** Run `SELECT pg_stat_statements_reset()` on every node after the rollout, let a
   representative window pass, collect a new bundle and re-run the analyzer. Compare the two
   reports to see what improved and catch regressions.
