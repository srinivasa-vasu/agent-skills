#!/usr/bin/env python3
"""
Render a schema review from findings.json: report.html (or report.md) and two change sets, each
with its undo: changes-minimal.sql / rollback-minimal.sql and changes-ideal.sql / rollback-ideal.sql.

analyze.py calls this automatically. Run it again after triage so the SQL matches the final
report. Set a finding's "status" to "rejected" (and "review_note" to why), or edit an action's
"sql", then:

    python3 render.py REVIEW_DIR/findings.json [--out DIR] [--accepted-only] [--format html|md]

Status values: proposed (default) | accepted | rejected. --accepted-only drops "proposed" too.
A finding's "profile" moves it between the change sets: "ideal" keeps it out of the minimal set;
"minimal" makes the ideal set use its minimal variant too.
Stdlib only. Never connects to a database.
"""

import argparse
import html
import json
import os
import re
import sys
from collections import OrderedDict, defaultdict

SEV_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
PHASES = [
    ("prepare", "Prepare: refresh optimizer statistics"),
    ("create", "Create: new and replacement indexes (built online, outside a transaction block)"),
    ("workload", "Workload: indexes proposed from statement text (built online; review each one)"),
    ("drop", "Drop: redundant indexes, then swap replacements in under the original names"),
    ("rewrite", "Rewrite: primary key / column type changes. FULL TABLE REWRITES"),
]
WORKLOAD_NOTE = """\
-- These indexes come from the statements in pg_stat_statements, not from the catalog alone. Each is
-- independent of the others and of the other phases. Before running this phase, for each index:
--   1. EXPLAIN (ANALYZE, DIST) the statements listed under it on staging, with real parameters,
--      after creating it: the plan should use it and read fewer rows.
--   2. Weigh the write cost: every index adds work to each INSERT/UPDATE/DELETE on the table.
-- To skip one, set its finding's "status" to "rejected" in findings.json and re-render
-- (python3 render.py findings.json); don't edit this file by hand. Undo: the rollback file's
-- phase=workload."""
REWRITE_WARNING = """\
-- !! Each statement below rewrites a whole table. Run in a maintenance window with application
-- !! writes stopped: concurrent DML during a YSQL table rewrite is not safe
-- !! (https://github.com/yugabyte/yugabyte-db/issues/19860). Take a backup first."""


PROFILES = ("minimal", "ideal")
PROFILE_DESC = {
    "minimal": "fixes access paths and waste (missing and redundant indexes, HASH on range-queried "
               "columns, statistics, primary-key reshapes); leaves write hot spots of range keys as they are",
    "ideal": "the same fixes, plus removing write hot spots (A1 bucket prefixes, HASHing monotonic keys)",
}


def in_profile(f, a, profile):
    """Does action a of finding f belong to the change set `profile`?"""
    override, ap = f.get("profile"), a.get("profile")
    if override == "ideal" and profile == "minimal":
        return False
    if override == "minimal" and profile == "ideal":
        return ap in (None, "minimal")
    return ap in (None, profile)


def profile_actions(f, profile):
    return [a for a in f["actions"] if in_profile(f, a, profile)]


def profile_text(f, profile):
    """What the change set `profile` does for f, following a review override."""
    prof = (f.get("data") or {}).get("profiles") or {}
    override = f.get("profile")
    if override == "ideal" and profile == "minimal":
        return "Left out of this set in review (\"profile\": \"ideal\")."
    if override == "minimal" and profile == "ideal":
        return ("Uses the minimal variant, set in review (\"profile\": \"minimal\"). "
                + (prof.get("minimal") or "")).strip()
    return prof.get(profile) or ("No change." if not profile_actions(f, profile) else "")


def differs(f):
    """The two change sets treat f differently (shown side by side in the report)."""
    return bool((f.get("data") or {}).get("profiles")) or any(a.get("profile") for a in f["actions"]) \
        or f.get("profile") in PROFILES


def included(f, accepted_only):
    st = f.get("status", "proposed")
    return st == "accepted" or (st == "proposed" and not accepted_only)


def plan(findings, accepted_only, profile="ideal"):
    """Pick the actions of one change set to emit, resolving overlaps between findings.

    Returns (by_phase, manual, skipped): lists of (finding, action) plus skip notes."""
    # most severe first inside every phase; a stable sort keeps a finding's own actions in order
    active = sorted((f for f in findings if included(f, accepted_only)), key=lambda f: SEV_ORDER[f["severity"]])
    # indexes dropped outright: replacements of them are pointless
    dropped = {a["target"]: f["id"] for f in active for a in profile_actions(f, profile)
               if a["kind"] == "drop" and a["phase"] == "drop"}
    # indexes the active phases drop or replace, and indexes that make a dropped index redundant
    handled = {a["target"]: f["id"] for f in active for a in profile_actions(f, profile)
               if a["phase"] == "drop" and a["kind"] in ("drop", "replace")}
    coverers = defaultdict(list)
    for f in active:
        if f["rule"] == "redundant-index" and f["data"].get("covered_by_index"):
            coverers[f["data"]["covered_by_index"]].append(f["object"])
    rejected_objects = {f["object"]: f for f in findings if f.get("status") == "rejected"}
    by_phase, manual, skipped, seen = defaultdict(list), [], [], {}
    for idx, covered in coverers.items():
        if idx in handled:
            skipped.append(f"CHECK: {idx} covers {', '.join(covered)} (dropped) and is itself changed by "
                           f"{handled[idx]}; confirm the new definition still serves their queries")
    for f in active:
        for a in profile_actions(f, profile):
            if a["phase"] == "manual":
                if a["kind"] == "drop" and a.get("target") in handled:
                    skipped.append(f"{f['id']}: manual drop of {a['target']} omitted, "
                                   f"{handled[a['target']]} already drops/replaces it")
                    continue
                if a["kind"] == "drop" and a.get("target") in rejected_objects:
                    rf = rejected_objects[a["target"]]
                    a = dict(a, note=(a.get("note") or "") + f"; NOTE: dropping it was rejected in {rf['id']}"
                             + (f" ({rf['review_note']})" if rf.get("review_note") else ""))
                if a["kind"] == "drop" and a.get("target") in coverers:
                    a = dict(a, note=(a.get("note") or "") + "; WARNING: keep it, it covers "
                                     + ", ".join(coverers[a["target"]]) + " which are dropped above")
                manual.append((f, a))
                continue
            if a.get("replaces") and a["replaces"] in dropped and dropped[a["replaces"]] != f["id"]:
                skipped.append(f"{f['id']}: {a['phase']} for {a['replaces']} skipped, "
                               f"the index is dropped by {dropped[a['replaces']]}")
                continue
            key = (a["phase"], a["kind"], a.get("target"), a["sql"])
            if a.get("target") and (a["phase"], a.get("target")) in seen and a["kind"] in ("drop", "replace"):
                skipped.append(f"{f['id']}: {a['phase']} of {a['target']} already handled by "
                               f"{seen[(a['phase'], a['target'])]}")
                continue
            if key in seen:
                continue
            seen[key] = f["id"]
            if a.get("target"):
                seen[(a["phase"], a["target"])] = f["id"]
            by_phase[a["phase"]].append((f, a))
    return by_phase, manual, skipped


def header_lines(doc, findings, accepted_only, what):
    meta = doc.get("meta", {})
    n_rej = sum(1 for f in findings if f.get("status") == "rejected")
    return [
        f"-- YugabyteDB schema review: {what} for database {meta.get('database')}",
        f"-- Generated from findings.json ({len(findings)} findings, {n_rej} rejected"
        + (", accepted only" if accepted_only else "") + f"); stats exported {meta.get('exported_at')}.",
        "-- REVIEW BEFORE RUNNING. Nothing in this file has been executed.",
    ]


def gate(phase_names, usage):
    names = ", ".join(f"'{p}'" for p in phase_names)
    lines = [
        "\\set ON_ERROR_STOP on",
        "\\if :{?phase}",
        "\\else",
        f"  \\echo 'Nothing executed. Run one phase at a time: {usage}'",
        "  \\quit",
        "\\endif",
        f"SELECT :'phase' NOT IN ({names}) AS phase_unknown \\gset",
        "\\if :phase_unknown",
        f"  \\echo 'Unknown phase ' :'phase' '. Use one of: {', '.join(phase_names)}'",
        "  \\quit",
        "\\endif",
    ]
    for p in phase_names:
        lines.append(f"SELECT :'phase' = '{p}' AS run_{p} \\gset")
    return lines


PK_ALTER_RE = re.compile(r"ALTER TABLE (\S+) DROP CONSTRAINT (\S+), ADD CONSTRAINT \S+ PRIMARY KEY \((.*)\);$", re.S)


def guard_pk(sql):
    """Run a primary-key change only while the key differs from the target, so re-running the
    rewrite phase (or running the ideal set after the minimal one) doesn't rewrite the table again.
    The check compares pg_get_indexdef without spaces; if it ever fails to match, the rewrite runs."""
    m = PK_ALTER_RE.match(sql.strip())
    if not m:
        return sql
    table, con, keys = m.groups()
    schema = table.split(".")[0].strip('"') if "." in table else "public"
    lit = lambda v: "'" + v.replace("'", "''") + "'"
    target = "(" + re.sub(r"\s+", "", keys) + ")"
    return (f"SELECT NOT EXISTS (SELECT 1 FROM pg_index x JOIN pg_class c ON c.oid = x.indexrelid "
            f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = {lit(schema)} "
            f"AND c.relname = {lit(con.strip(chr(34)))} AND strpos(regexp_replace(pg_get_indexdef(x.indexrelid), "
            f"'\\s', '', 'g'), {lit(target)}) > 0) AS pk_change \\gset\n"
            f"\\if :pk_change\n{sql}\n\\else\n\\echo '{table}: primary key already ({keys.replace(chr(39), '')}), skipped'\n"
            "\\endif")


def comment_block(sql):
    return "\n".join("-- " + line if line.strip() else "--" for line in sql.splitlines())


def action_comment(f, a):
    line = f"-- {f['id']} [{f['severity']}] {f['rule']}: {f['object']}"
    if a.get("note"):
        line += f"\n--   {a['note']}"
    return line


MANUAL_NOTE = """\
-- Each item needs a decision this review can't make: a placeholder to fill (<column>), a choice
-- between options, a uniqueness rule to keep, or a drop to confirm. Read the finding in the report,
-- answer its "decide" questions, then copy the statement to a session and run it by hand."""


def statement_comments(f):
    """Up to three of the statements behind a workload index, as comment lines."""
    out = []
    for s in (f.get("data") or {}).get("statements", [])[:3]:
        if isinstance(s, dict) and "calls" in s:
            mean = s.get("mean_ms", s["total_time_ms"] / max(s["calls"], 1))
            out.append(f"--   serves ({s['calls']:,} calls, mean {mean:,.1f} ms): {short_query(s['query'], 110)}")
    return out


def render_changes(doc, findings, accepted_only, profile="ideal"):
    by_phase, manual, skipped = plan(findings, accepted_only, profile)
    phase_names = [p for p, _ in PHASES]
    fn, other = f"changes-{profile}.sql", [p for p in PROFILES if p != profile][0]
    L = header_lines(doc, findings, accepted_only, f"{profile} change set")
    L += [f"-- {profile.capitalize()}: {PROFILE_DESC[profile]}.",
          f"-- The other set is changes-{other}.sql. Run one of them, not both.",
          "--",
          "-- Run the phases in order, verifying plans and latency between them (references/review-mode.md):"]
    for p, title in PHASES:
        n = len(by_phase.get(p, []))
        L.append(f"--   ysqlsh -v phase={p:<8} -f {fn}   {n:>3} change(s)  {title.split(':')[0]}")
    L += ["-- Inside each phase, changes run most severe first: high, then medium, then low.",
          "-- workload: indexes proposed from statement text. Runnable; review each one first (see the phase).",
          "-- \"Manual decisions\" at the end are commented out: each needs a decision; run them by hand.",
          f"-- Undo with rollback-{profile}.sql, phase by phase in reverse order.", ""]
    L += gate(phase_names, f"ysqlsh -v phase=prepare|create|workload|drop|rewrite -f {fn}")
    for p, title in PHASES:
        L += ["", f"-- {'=' * 96}", f"-- {title}", f"-- {'=' * 96}"]
        if p == "rewrite":
            L.append(REWRITE_WARNING)
        if p == "workload":
            L.append(WORKLOAD_NOTE)
        L.append(f"\\if :run_{p}")
        items = by_phase.get(p, [])
        if not items:
            L.append("-- (nothing)")
        sev = None
        for f, a in items:
            if f["severity"] != sev:
                sev = f["severity"]
                L += ["", f"-- ---- {sev} " + "-" * (90 - len(sev))]
            L += ["", action_comment(f, a)] + statement_comments(f) + [guard_pk(a["sql"])]
        L += ["", f"\\echo 'phase {p}: done'", "\\endif"]
    L += ["", f"-- {'=' * 96}", "-- Manual decisions (commented out; need a choice or confirmation first)",
          f"-- {'=' * 96}", MANUAL_NOTE]
    sev = None
    for f, a in manual:
        if f["severity"] != sev:
            sev = f["severity"]
            L += ["", f"-- ---- {sev} " + "-" * (90 - len(sev))]
        L += ["", action_comment(f, a)] + [f"--   decide: {q}" for q in f.get("needs_confirmation") or []]
        L.append(comment_block(a["sql"]))
    if skipped:
        L += ["", "-- Skipped as overlapping:"] + [f"--   {s}" for s in skipped]
    return "\n".join(L) + "\n"


def render_rollback(doc, findings, accepted_only, profile="ideal"):
    by_phase, _, _ = plan(findings, accepted_only, profile)
    order = ["rewrite", "drop", "workload", "create"]
    fn = f"rollback-{profile}.sql"
    L = header_lines(doc, findings, accepted_only, f"rollback of the {profile} change set")
    L += ["--",
          f"-- Undo changes-{profile}.sql phase by phase, in this order:"]
    for p in order:
        L.append(f"--   ysqlsh -v phase={p:<8} -f {fn}")
    L += ["-- Recreated indexes come from pg_get_indexdef, which omits SPLIT AT/INTO clauses: re-add them",
          "-- from schema.sql (ysql_dump --include-yb-metadata) for range-sharded indexes.", ""]
    L += gate(order, f"ysqlsh -v phase=rewrite|drop|workload|create -f {fn}")
    for p in order:
        title = dict(PHASES)[p]
        L += ["", f"-- {'=' * 96}", f"-- Undo {title[0].lower() + title[1:]}", f"-- {'=' * 96}"]
        if p == "rewrite":
            L.append(REWRITE_WARNING)
        L.append(f"\\if :run_{p}")
        items = [(f, a) for f, a in reversed(by_phase.get(p, [])) if a.get("rollback")]
        if not items:
            L.append("-- (nothing)")
        for f, a in items:
            L += ["", f"-- undo {f['id']} {f['rule']}: {f['object']}", guard_pk(a["rollback"])]
        L += ["", f"\\echo 'rollback {p}: done'", "\\endif"]
    return "\n".join(L) + "\n"


RULE_LABELS = {
    "no-primary-key": "Tables without a primary key",
    "invalid-index": "Invalid indexes",
    "hash-on-range-type": "HASH-sharded date/time columns",
    "monotonic-range-key": "Monotonic range keys (write hot spots)",
    "low-cardinality-hash": "Low-cardinality HASH keys",
    "null-heavy-hash": "NULL-heavy HASH columns",
    "skewed-hash": "Skewed HASH columns",
    "range-hot-tails": "Per-value write hot spots",
    "range-single-tablet": "Range indexes on a single tablet",
    "partial-keyed-on-predicate": "Partial indexes keyed on their predicate",
    "partial-index-parameterized": "Partial indexes vs bind parameters",
    "redundant-index": "Redundant indexes",
    "pk-range-twin": "Indexes repeating the primary key with range sharding",
    "unused-index": "Unused indexes",
    "fk-without-index": "Foreign keys without an index",
    "fk-type-mismatch": "Foreign key type mismatches",
    "int-sequence": "INT sequence-backed columns",
    "multi-column-gin": "Multi-column GIN indexes",
    "scan-heavy-statement": "Scan-heavy statements",
    "table-full-scans": "Tables read in full repeatedly",
    "statement-no-index": "Statements without a usable index",
    "hash-key-partly-bound": "Statements binding part of a HASH key",
    "range-on-hash-column": "Range filters or sorts on HASH columns",
    "statement-weak-index": "Indexes serving part of a filter",
    "missing-statistics": "Missing optimizer statistics",
    "schema-only": "Schema-only review",
    "range-default": "Range sharding is the default",
}


def rule_label(rule):
    return RULE_LABELS.get(rule, rule.replace("-", " ").capitalize())


def group_findings(findings):
    """[(rule, label, [findings])]: worst severity first, then larger groups. Finding order (and
    IDs) inside a group is unchanged."""
    groups = OrderedDict()
    for f in findings:
        groups.setdefault(f["rule"], []).append(f)
    return [(r, rule_label(r), fs) for r, fs in sorted(
        groups.items(), key=lambda kv: (min(SEV_ORDER[f["severity"]] for f in kv[1]), -len(kv[1]), rule_label(kv[0])))]


def type_counts(fs):
    c = defaultdict(int)
    for f in fs:
        c[f["severity"]] += 1
    return c


REPORT_SQL_LINES = 12      # longer change lists are truncated in report.md (report.html and the .sql files have all)
PHASE_LABEL = {"prepare": "prepare", "create": "create", "workload": "workload (review each)", "drop": "drop",
               "rewrite": "rewrite",
               "manual": "manual (commented out in the change set)"}


def def_label(data, key, label):
    """"Covered by" -> "Covered by the primary key" when that definition is a primary key."""
    return f"{label} the primary key" if label == "Covered by" and data.get(key + "_label") else \
        (f"{label} (primary key)" if data.get(key + "_label") else label)


def current_section(data):
    """The index definitions a finding is about, as they exist now (pg_get_indexdef: SPLIT clauses
    are not included)."""
    if data.get("redundant"):
        return [f"**{def_label(data, 'redundant', 'Current')}:**\n", "```sql\n" + data["redundant"] + ";\n```\n",
                f"**{def_label(data, 'covered_by', 'Covered by')}:**\n", "```sql\n" + data["covered_by"] + ";\n```\n"]
    if data.get("definition"):
        return [f"**{def_label(data, 'definition', 'Current')}:**\n", "```sql\n" + data["definition"] + ";\n```\n"]
    if data.get("indexes"):
        return ["**Current:**\n", "```sql\n" + "\n".join(d + ";" for d in data["indexes"]) + "\n```\n"]
    return []


def short_query(q, n):
    q = re.sub(r"\s+", " ", q).strip()
    return q if len(q) <= n else q[:n - 1].rstrip() + "…"


def statement_rows(data):
    """[(calls, total ms, mean ms, share, query)] for findings backed by statements."""
    return [(s["calls"], s["total_time_ms"], s.get("mean_ms", s["total_time_ms"] / max(s["calls"], 1)),
             s.get("share"), re.sub(r"\s+", " ", s["query"])) for s in data.get("statements") or []
            if isinstance(s, dict) and "calls" in s]


def statements_section(data):
    rows = statement_rows(data)
    if not rows:
        return []
    L = ["**Statements:**\n", "| calls | total ms | mean ms | share | query |", "|---|---|---|---|---|"]
    for calls, tot, mean, share, q in rows:
        sh = "" if share is None else f"{share:.1%}"
        L.append(f"| {calls:,} | {tot:,.0f} | {mean:,.1f} | {sh} | `{short_query(q, 160).replace('|', chr(92) + '|')}` |")
    return L + [""]


def profile_sections(f, accepted_only=False):
    """report.md: a finding's changes, once when both sets agree, else per set with its explanation."""
    if not differs(f):
        return changes_section(f["actions"]) if f["actions"] else []
    L = []
    for p in PROFILES:
        acts = profile_actions(f, p)
        L.append(f"**{p.capitalize()} (changes-{p}.sql):** {profile_text(f, p)}\n")
        if acts:
            L += changes_section(acts, title=None)
    return L


def changes_section(actions, title="**Changes:**\n"):
    """One line per phase (with statement count and distinct notes), then the SQL, capped."""
    L = [title] if title else []
    by_phase = defaultdict(list)
    for a in actions:
        by_phase[a["phase"]].append(a)
    for p in ["prepare", "create", "workload", "drop", "rewrite", "manual"]:
        acts = by_phase.get(p)
        if not acts:
            continue
        notes = list(dict.fromkeys(a["note"] for a in acts if a.get("note")))
        count = f" ×{len(acts)}" if len(acts) > 1 else ""
        L.append(f"- `{PHASE_LABEL[p]}`{count}" + (f": {'; '.join(notes)}" if notes else ""))
    lines = []
    for a in actions:
        # the report shows the statements; the .sql files keep the ysqlsh re-run guards (\gset, \if)
        sql = "\n".join(line for line in a["sql"].splitlines()
                         if not line.lstrip().startswith("\\") and not line.rstrip().endswith("\\gset"))
        lines += (comment_block(sql) if a["phase"] == "manual" else sql).splitlines()
    if len(lines) > REPORT_SQL_LINES:
        more = len(lines) - REPORT_SQL_LINES
        lines = lines[:REPORT_SQL_LINES] + [f"-- … {more} more line(s): see the change set files"]
    L.append("\n```sql\n" + "\n".join(lines) + "\n```\n")
    return L


def set_counts(findings, accepted_only, profile):
    by_phase, manual, _ = plan(findings, accepted_only, profile)
    return (", ".join(f"{p} {len(by_phase[p])}" for p, _ in PHASES if by_phase.get(p)) or "no changes") \
        + f", {len(manual)} manual"


def skipped_all(findings, accepted_only):
    """Overlap notes of both sets; a note that only one set has is labeled with it."""
    per = {p: plan(findings, accepted_only, p)[2] for p in PROFILES}
    both = [x for x in per["ideal"] if x in per["minimal"]]
    return both + [f"[{p}] {x}" for p in PROFILES for x in per[p] if x not in both]


def render_report(doc, findings, accepted_only):
    meta = doc.get("meta", {})
    live = [f for f in findings if f.get("status") != "rejected"]
    rejected = [f for f in findings if f.get("status") == "rejected"]
    skipped = skipped_all(findings, accepted_only)
    prev_rule = None
    L = [f"# YugabyteDB schema review: {meta.get('database')}\n",
         f"- Exported: {meta.get('exported_at')}  \n- Version: {meta.get('version')}  ",
         f"- Nodes: {meta.get('node_count')} {meta.get('placements') or ''}  \n"
         f"- Tables: {doc.get('table_count')}, indexes: {doc.get('index_count')}  ",
         f"- Statements: {doc.get('statement_count', 0)} ({doc.get('statement_source') or 'none'})  \n"
         f"- Usage files: {doc.get('usage_file_count', 0)}\n"]
    env = doc.get("environment")
    if env:
        rows, tables = environment_rows(env)
        L.append("## Environment\n")
        L += [f"- **{k}:** {v}" for k, v in rows] + [""]
        if tables:
            L.append("| Largest tables | total size | of which indexes |\n|---|---|---|")
            L += [f"| `{t}` | {tot} | {ix} |" for t, tot, ix in tables] + [""]
    if doc.get("warnings"):
        L.append("## Bundle warnings\n")
        L += [f"- {x}" for x in doc["warnings"]]
        L.append("")
    counts = defaultdict(int)
    for f in live:
        counts[f["severity"]] += 1
    L.append("## Summary\n")
    L.append("| Severity | Count |\n|---|---|")
    L += [f"| {s} | {counts[s]} |" for s in SEV_ORDER if counts[s]]
    if rejected:
        L.append(f"| rejected in review | {len(rejected)} |")
    if live:
        L.append("\n### By finding type\n")
        L.append("| Finding type | Total | high | medium | low | info |\n|---|---|---|---|---|---|")
        for rule, label, fs in group_findings(live):
            c = type_counts(fs)
            L.append(f"| {label} (`{rule}`) | {len(fs)} | " + " | ".join(str(c[s] or "") for s in SEV_ORDER) + " |")
    L.append("\nEvidence: **schema** = from DDL (candidate), **stats** = backed by pg_stats/row counts, "
             "**workload** = backed by statements/usage.\n")
    L.append("The changes come as two sets; run one of them, phase by phase, with its own undo file:\n")
    for p in PROFILES:
        L.append(f"- **{p}** (`changes-{p}.sql`, `rollback-{p}.sql`): {PROFILE_DESC[p]}. "
                 f"{set_counts(findings, accepted_only, p)}.")
    L.append(f"\n{sum(1 for f in live if differs(f))} finding(s) differ between the sets; each shows both. "
             "Phases: `prepare` → `create` → `workload` → `drop` → `rewrite`. `workload` holds the indexes "
             "proposed from statement text: runnable, but review each one first. Only `manual` items, which "
             "need a decision or a placeholder filled, are commented out.\n")
    L.append("## Findings\n")
    for f in [f for _, _, fs in group_findings(live) for f in fs]:
        if f["rule"] != prev_rule:
            n = sum(1 for x in live if x["rule"] == f["rule"])
            L.append(f"### {rule_label(f['rule'])} ({n})\n")
        prev_rule = f["rule"]
        tag = " (accepted)" if f.get("status") == "accepted" else ""
        L.append(f"#### {f['id']} [{f['severity']}] {f['title']} — `{f['object']}`{tag}\n")
        L.append(f"*Rule `{f['rule']}` · evidence: {f['evidence']} · confidence: {f['confidence']} · "
                 f"see `{f['reference']}`*\n")
        L.append(f"{f['detail']}\n\n**Recommendation:** {f['recommendation']}\n")
        if f.get("review_note"):
            L.append(f"**Review note:** {f['review_note']}\n")
        L += current_section(f.get("data") or {})
        L += statements_section(f.get("data") or {})
        L += profile_sections(f)
        if f["needs_confirmation"]:
            L.append("**Confirm:**\n")
            L += [f"- [ ] {q}" for q in f["needs_confirmation"]]
            L.append("")
    if rejected:
        L.append("## Rejected in review (excluded from both change sets)\n")
        L += [f"- {f['id']} {f['rule']} `{f['object']}`: {f.get('review_note') or 'no note'}" for f in rejected]
        L.append("")
    if skipped:
        L.append("## Overlapping changes (emitted once)\n")
        L += [f"- {s}" for s in skipped]
        L.append("")
    grouped = defaultdict(list)
    for f in live:
        for q in f["needs_confirmation"]:
            grouped[q].append(f["id"])
    if grouped:
        L.append("## Questions for the customer\n")
        L += [f"- ({', '.join(ids)}) {q}" for q, ids in grouped.items()]
        L.append("")
    if any(f["rule"] in ("redundant-index", "unused-index") for f in live):
        L.append("## Before dropping any index\n")
        L.append("- No query hint (`pg_hint_plan` `IndexScan(t idx)`) or application code names it.")
        L.append("- Usage counters were collected on **every** node (they are per node) over a full business cycle.")
        L.append("- It doesn't back a constraint the application relies on (checked automatically for PK/UNIQUE/FK).")
        L.append("- Keep the rollback file; drop one index at a time on busy systems and watch latency.\n")
    top = doc.get("top_statements") or []
    if top:
        L.append(f"## Top {len(top)} statements by total time\n")
        L.append("| # | calls | total ms | mean ms | rows | DocDB rows scanned | nodes | query |\n"
                 "|---|---|---|---|---|---|---|---|")
        for n, s in enumerate(top, 1):
            q = re.sub(r"\s+", " ", s["query"])[:120].replace("|", "\\|")
            scanned = "" if s.get("docdb_rows_scanned") is None else format(s["docdb_rows_scanned"], ",")
            L.append(f"| {n} | {s['calls']:,} | {s['total_time_ms']:,.0f} | "
                     f"{s['total_time_ms'] / max(s['calls'], 1):,.1f} | {s['rows']:,} | {scanned} | "
                     f"{len(s.get('nodes') or [])} | `{q}` |")
        L.append("")
    return "\n".join(L)


# --------------------------------------------------------------------------- HTML report

HTML_CSS = """
:root { --bg:#fff; --fg:#1d2330; --muted:#5b6475; --line:#e3e6ec; --card:#f7f8fa; --code:#f1f3f6;
        --high:#c62828; --medium:#e08a00; --low:#2e7d32; --info:#546e7a; --accent:#2f5bd3; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#14171c; --fg:#e4e7ec; --muted:#9aa3b2; --line:#2a2f38; --card:#1b1f26; --code:#20252d;
          --high:#ef5350; --medium:#ffa726; --low:#66bb6a; --info:#90a4ae; --accent:#7b9cff; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.55 -apple-system, BlinkMacSystemFont,
       "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
main { max-width: 1100px; margin: 0 auto; padding: 28px 24px 60px; }
h1 { font-size: 26px; margin: 0 0 6px; } h2 { font-size: 20px; margin: 36px 0 12px; padding-bottom: 6px;
     border-bottom: 1px solid var(--line); } h3 { font-size: 16px; margin: 0; }
a { color: var(--accent); text-decoration: none; } a:hover { text-decoration: underline; }
code, pre { font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
code { background: var(--code); padding: 1px 5px; border-radius: 4px; }
pre { background: var(--code); padding: 12px 14px; border-radius: 6px; overflow: auto; max-height: 420px;
      margin: 8px 0; white-space: pre; }
pre code { background: none; padding: 0; }
.meta { color: var(--muted); display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
        gap: 2px 24px; margin: 10px 0 0; }
.cards { display: flex; gap: 12px; flex-wrap: wrap; margin: 6px 0 4px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 10px 16px;
        min-width: 120px; cursor: pointer; user-select: none; }
.card .n { font-size: 26px; font-weight: 700; } .card .l { color: var(--muted); font-size: 13px; }
.card.off { opacity: .35; }
.sev { display: inline-block; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .03em;
       color: #fff; border-radius: 4px; padding: 1px 7px; vertical-align: 2px; }
.sev.high { background: var(--high); } .sev.medium { background: var(--medium); }
.sev.low { background: var(--low); } .sev.info { background: var(--info); }
.n.high { color: var(--high); } .n.medium { color: var(--medium); } .n.low { color: var(--low); }
.n.info { color: var(--info); }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td { text-align: left; padding: 6px 10px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
table.stmts th, table.stmts td.n { white-space: nowrap; }
table.stmts td.n { text-align: right; }
table.stmts td.q { width: 100%; }
table.stmts td.q code { display: block; white-space: pre-wrap; overflow-wrap: anywhere; padding: 4px 8px; }
.finding { background: var(--card); border: 1px solid var(--line); border-left: 5px solid var(--info);
           border-radius: 8px; padding: 14px 18px; margin: 14px 0; }
.finding.high { border-left-color: var(--high); } .finding.medium { border-left-color: var(--medium); }
.finding.low { border-left-color: var(--low); }
.finding .sub { color: var(--muted); font-size: 13px; margin: 4px 0 10px; }
.finding .obj { font-weight: 400; }
/* collapsed group (hidden="until-found" keeps the box for find-in-page): takes no space */
.group[hidden] { border: 0; padding: 0; margin: 0; min-height: 0; height: 0; overflow: hidden; }
.label { font-weight: 600; margin: 12px 0 4px; }
.phases { margin: 4px 0; padding-left: 20px; } .phases li { margin: 2px 0; }
.ph { font: 12px ui-monospace, Menlo, monospace; background: var(--code); border-radius: 4px; padding: 1px 6px; }
details > summary { cursor: pointer; font-weight: 600; margin: 10px 0 4px; }
details.env > summary { font-size: 20px; margin-top: 24px; }
ul.check { list-style: none; padding-left: 4px; } ul.check li::before { content: "[ ] "; color: var(--muted);
           font-family: ui-monospace, Menlo, monospace; }
.warn li { margin: 3px 0; }
.accepted { color: var(--low); font-size: 13px; font-weight: 600; }
.hidden { display: none; }
.sets { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; margin-top: 8px; }
.set { border: 1px solid var(--border, #8884); border-radius: 8px; padding: 4px 12px 8px; min-width: 0; }
.set p { margin: 4px 0 6px; }
.pf { font: 12px ui-monospace, Menlo, monospace; color: var(--muted); font-weight: 400; margin-left: 6px; }
h4 { font-size: 16px; margin: 0; }
h3.grph { font-size: 17px; margin: 28px 0 4px; } h3.grph .cnt { color: var(--muted); font-weight: 400; }
tr.grp td { background: var(--card); font-weight: 600; padding-top: 10px; }
tr.grp td .cnt { color: var(--muted); font-weight: 400; }
.fold, .grph .fold { cursor: pointer; display: inline-block; width: 18px; color: var(--muted); user-select: none; }
tr.folded { display: none; }
.foldall { margin: 6px 0 2px; } .foldall button { font: inherit; font-size: 13px; cursor: pointer; margin-right: 6px;
  background: var(--card); color: inherit; border: 1px solid var(--border, #8884); border-radius: 6px; padding: 2px 10px; }
.typetab td:nth-child(n+2), .typetab th:nth-child(n+2) { text-align: right; width: 70px; }
footer { color: var(--muted); font-size: 13px; margin-top: 40px; }
"""

FOLD_OVER = 10    # finding-type groups with more findings than this start collapsed in the HTML report

HTML_JS = """
function setFold(k, folded) {
  document.querySelectorAll('[data-fold="' + k + '"]').forEach(function (b) { b.textContent = folded ? '\u25b8' : '\u25be'; });
  document.querySelectorAll('tr[data-sev][data-grp="' + k + '"]').forEach(function (r) { r.classList.toggle('folded', folded); });
  // a collapsed group's cards (and their heading) disappear: the index table above lists the group.
  // hidden="until-found" keeps them reachable by find-in-page, which fires beforematch to unfold
  document.querySelectorAll('.group[data-grp="' + k + '"]').forEach(function (g) {
    g.classList.toggle('folded', folded);
    if (folded) { g.setAttribute('hidden', 'until-found'); } else { g.removeAttribute('hidden'); }
  });
}
document.addEventListener('beforematch', function (e) {
  var g = e.target.closest && e.target.closest('.group');
  if (g && g.classList.contains('folded')) { setFold(g.getAttribute('data-grp'), false); }
});
document.querySelectorAll('.fold[data-fold]').forEach(function (b) {
  b.addEventListener('click', function (e) {
    e.preventDefault();
    var k = b.getAttribute('data-fold');
    setFold(k, !document.querySelector('.group[data-grp="' + k + '"]').classList.contains('folded'));
  });
});
document.querySelectorAll('.foldall button').forEach(function (b) {
  b.addEventListener('click', function () {
    var folded = b.getAttribute('data-act') === 'collapse';
    document.querySelectorAll('.group[data-grp]').forEach(function (g) { setFold(g.getAttribute('data-grp'), folded); });
  });
});
// a link to a finding or a group opens that group first
function openFor(hash) {
  var el = hash && document.getElementById(hash.slice(1));
  var g = el && (el.closest('.group') || (el.parentElement && el.parentElement.closest('.group')));
  if (g && g.classList.contains('folded')) { setFold(g.getAttribute('data-grp'), false); if (el.scrollIntoView) { el.scrollIntoView(); } }
}
document.querySelectorAll('a[href^="#"]').forEach(function (a) {
  a.addEventListener('click', function () { setTimeout(function () { openFor(a.getAttribute('href')); }, 0); });
});
window.addEventListener('hashchange', function () { openFor(location.hash); });
openFor(location.hash);
document.querySelectorAll('.card[data-sev]').forEach(function (c) {
  c.addEventListener('click', function () {
    c.classList.toggle('off');
    var sev = c.getAttribute('data-sev'), off = c.classList.contains('off');
    document.querySelectorAll('[data-sev="' + sev + '"]').forEach(function (el) {
      if (el !== c) el.classList.toggle('hidden', off);
    });
    // hide a finding-type group (and its index row) once all its findings are hidden
    document.querySelectorAll('.group[data-grp]').forEach(function (g) {
      g.classList.toggle('hidden', g.querySelectorAll('section.finding:not(.hidden)').length === 0);
    });
    document.querySelectorAll('tr.grp').forEach(function (r) {
      var k = r.getAttribute('data-grp');
      r.classList.toggle('hidden',
        document.querySelectorAll('tr[data-sev][data-grp="' + k + '"]:not(.hidden)').length === 0);
    });
  });
});
"""


def _h(text):
    """Escape, then render `code` spans and link finding ids (F012) to their cards."""
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(str(text if text is not None else ""), quote=False))
    return re.sub(r"\bF\d{3,}\b", lambda mm: f'<a href="#{mm.group(0)}">{mm.group(0)}</a>', out)


def _sql_lines(actions):
    lines = []
    for a in actions:
        sql = "\n".join(line for line in a["sql"].splitlines()
                        if not line.lstrip().startswith("\\") and not line.rstrip().endswith("\\gset"))
        lines.append(comment_block(sql) if a["phase"] == "manual" else sql)
    return "\n".join(lines)


def _changes_html(actions):
    """A finding's changes: one line per phase with its notes, then the SQL."""
    H = ['<ul class="phases">']
    by_phase = defaultdict(list)
    for a in actions:
        by_phase[a["phase"]].append(a)
    for p in ["prepare", "create", "workload", "drop", "rewrite", "manual"]:
        acts = by_phase.get(p)
        if acts:
            notes = list(dict.fromkeys(a["note"] for a in acts if a.get("note")))
            cnt = f" &times;{len(acts)}" if len(acts) > 1 else ""
            H.append(f'<li><span class="ph">{html.escape(PHASE_LABEL[p])}</span>{cnt}'
                     + (f": {_h('; '.join(notes))}" if notes else "") + "</li>")
    H.append('</ul><details open><summary>SQL</summary><pre><code>'
             + html.escape(_sql_lines(actions)) + "</code></pre></details>")
    return H


def human_bytes(n):
    if n is None:
        return "n/a"
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


def environment_rows(env):
    """[(label, value)] summary lines and [(table, total, indexes)] of the largest tables."""
    rows = [("Engine", env.get("engine") or "unknown")]
    if env.get("database_bytes") is not None:
        rows.append(("Database size", human_bytes(env["database_bytes"])
                     + (" (sum of table and index sizes; tablet-leader estimates)" if env.get("database_bytes_estimated") else "")))
    if env.get("object_counts"):
        rows.append(("Objects", ", ".join(f"{v:,} {k}" for k, v in env["object_counts"].items())))
    if env.get("data_types"):
        rows.append(("Column types", ", ".join(f"{d['data_type']} ({d['columns']:,})" for d in env["data_types"])))
    if env.get("extensions"):
        rows.append(("Extensions", ", ".join(f"{e['name']} {e['version']}" for e in env["extensions"])))
    if env.get("busiest_tables"):
        rows.append(("Busiest tables (rows written per second)", ", ".join(
            f"{b['table']} {b['writes_per_s']:,.3g}" for b in env["busiest_tables"])
            + f" ({env['busiest_tables'][0]['source']})"))
    if env.get("connections"):
        rows.append(("Connections at collection (all nodes)",
                     ", ".join(f"{v:,} {k}" for k, v in sorted(env["connections"].items(), key=lambda x: -x[1]))))
    if env.get("stats_reset"):
        rows.append(("Statistics since", ", ".join(env["stats_reset"])))
    tables = [(t["table"], human_bytes(t["total_bytes"]), human_bytes(t.get("indexes_bytes")))
              for t in env.get("largest_tables") or []]
    return rows, tables


def short_version(v):
    """'PostgreSQL 15.12-YB-2026.1.2.0-b0 on aarch64-...' -> 'YugabyteDB 2026.1.2.0-b0 (PG 15.12)'."""
    m = re.search(r"PostgreSQL (\d+(?:\.\d+)*)-YB-(\S+)", v or "")
    return f"YugabyteDB {m.group(2)} (PG {m.group(1)})" if m else (v or "unknown")


def render_report_html(doc, findings, accepted_only):
    meta = doc.get("meta", {})
    live = [f for f in findings if f.get("status") != "rejected"]
    rejected = [f for f in findings if f.get("status") == "rejected"]
    skipped = skipped_all(findings, accepted_only)
    counts = defaultdict(int)
    for f in live:
        counts[f["severity"]] += 1
    title = f"YugabyteDB schema review: {meta.get('database')}"
    H = ["<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8">',
         '<meta name="viewport" content="width=device-width, initial-scale=1">',
         f"<title>{html.escape(title)}</title><style>{HTML_CSS}</style></head><body><main>",
         f"<h1>{html.escape(title)}</h1>", '<div class="meta">']
    for k, v in (("Exported", meta.get("exported_at") or "n/a (schema.sql)"),
                 ("Version", short_version(meta.get("version"))),
                 ("Nodes", f"{meta.get('node_count') or 'n/a'} {' '.join(meta.get('placements') or [])}"),
                 ("Tables / indexes", f"{doc.get('table_count')} / {doc.get('index_count')}"),
                 ("Statements", f"{doc.get('statement_count', 0)} ({doc.get('statement_source') or 'none'})"),
                 ("Usage files", doc.get("usage_file_count", 0))):
        H.append(f"<div><b>{k}:</b> {html.escape(str(v))}</div>")
    H.append("</div>")

    H.append("<h2>Summary</h2><div class=\"cards\">")
    for sev in SEV_ORDER:
        if counts[sev]:
            H.append(f'<div class="card" data-sev="{sev}" title="Click to show/hide">'
                     f'<div class="n {sev}">{counts[sev]}</div><div class="l">{sev}</div></div>')
    if rejected:
        H.append(f'<div class="card"><div class="n">{len(rejected)}</div><div class="l">rejected in review</div></div>')
    H.append("</div>")
    H.append('<p class="sub">Click a severity to show or hide it. Evidence: <b>schema</b> = from DDL '
             "(candidate), <b>stats</b> = backed by pg_stats/row counts, <b>workload</b> = backed by "
             "statements/usage.</p>")
    H.append('<h3 class="grph">Change sets</h3><p>The changes come as two sets. Run one of them, phase by '
             "phase (<code>prepare</code> &rarr; <code>create</code> &rarr; <code>workload</code> &rarr; "
             "<code>drop</code> &rarr; <code>rewrite</code>), with its own undo file:</p><ul>")
    for p in PROFILES:
        H.append(f"<li><b>{p.capitalize()}</b>: <code>changes-{p}.sql</code> / <code>rollback-{p}.sql</code>: "
                 f"{html.escape(PROFILE_DESC[p])}. <span class=\"sub\">{set_counts(findings, accepted_only, p)}"
                 "</span></li>")
    H.append(f"</ul><p>{sum(1 for f in live if differs(f))} finding(s) differ between the sets; each shows both "
             "variants. <code>workload</code> holds the indexes proposed from statement text: runnable, but "
             "review each one first. Only <code>manual</code> items, which need a decision or a placeholder "
             "filled, are commented out.</p>")

    groups = group_findings(live)
    if groups:
        H.append('<h3 class="grph">By finding type</h3><table class="typetab"><tr><th>Finding type</th>'
                 '<th>Total</th>' + "".join(f'<th><span class="sev {s}">{s}</span></th>' for s in SEV_ORDER) + "</tr>")
        for rule, label, fs in groups:
            c = type_counts(fs)
            H.append(f'<tr><td><a href="#g-{rule}">{html.escape(label)}</a> <code>{rule}</code></td><td>{len(fs)}</td>'
                     + "".join(f"<td>{c[s] or ''}</td>" for s in SEV_ORDER) + "</tr>")
        H.append("</table>")

    env = doc.get("environment")
    if env:
        rows, tables = environment_rows(env)
        H.append('<details class="env"><summary>Environment</summary><ul class="warn">')
        H += [f"<li><b>{html.escape(k)}:</b> {html.escape(str(v))}</li>" for k, v in rows]
        H.append("</ul>")
        if tables:
            H.append('<table class="stmts"><tr><th>Largest tables</th><th>total size</th><th>of which indexes</th></tr>')
            H += [f'<tr><td><code>{html.escape(t)}</code></td><td class="n">{tot}</td><td class="n">{ix}</td></tr>'
                  for t, tot, ix in tables]
            H.append("</table>")
        H.append("</details>")
    if doc.get("warnings"):
        H.append('<h2>Bundle warnings</h2><ul class="warn">')
        H += [f"<li>{_h(w)}</li>" for w in doc["warnings"]]
        H.append("</ul>")

    if live:
        H.append("<h2>Findings</h2>"
                 '<div class="foldall"><button data-act="expand">Expand all</button>'
                 '<button data-act="collapse">Collapse all</button>'
                 f'<span class="cnt">groups with more than {FOLD_OVER} findings start collapsed</span></div>'
                 "<table><tr><th>ID</th><th>Severity</th><th>Finding</th><th>Object</th><th>Evidence</th></tr>")
        for rule, label, fs in groups:
          folded = len(fs) > FOLD_OVER
          H.append(f'<tr class="grp" data-grp="{rule}"><td colspan="5"><span class="fold" data-fold="{rule}">'
                   f'{"&#9656;" if folded else "&#9662;"}</span><a href="#g-{rule}">{html.escape(label)}</a> '
                   f'<span class="cnt">({len(fs)})</span></td></tr>')
          fold_cls = ' class="folded"' if folded else ""
          for f in fs:
            H.append(f'<tr data-sev="{f["severity"]}" data-grp="{rule}"{fold_cls}><td><a href="#{f["id"]}">{f["id"]}</a></td>'
                     f'<td><span class="sev {f["severity"]}">{f["severity"]}</span></td>'
                     f'<td>{_h(f["title"])}</td><td><code>{html.escape(f["object"])}</code></td>'
                     f'<td>{f["evidence"]}</td></tr>')
        H.append("</table>")

    prev_rule = None
    for f in [f for _, _, fs in groups for f in fs]:
        if f["rule"] != prev_rule:
            if prev_rule is not None:
                H.append("</div>")
            prev_rule = f["rule"]
            n = sum(1 for x in live if x["rule"] == f["rule"])
            folded = n > FOLD_OVER
            fold_attr = ' class="group folded" hidden="until-found"' if folded else ' class="group"'
            H.append(f'<div{fold_attr} data-grp="{f["rule"]}">'
                     f'<h3 class="grph" id="g-{f["rule"]}"><span class="fold" data-fold="{f["rule"]}">'
                     f'{"&#9656;" if folded else "&#9662;"}</span>'
                     f'{html.escape(rule_label(f["rule"]))} <span class="cnt">({n})</span></h3>')
        d = f.get("data") or {}
        H.append(f'<section class="finding {f["severity"]}" id="{f["id"]}" data-sev="{f["severity"]}">')
        acc = ' <span class="accepted">(accepted)</span>' if f.get("status") == "accepted" else ""
        H.append(f'<h4><span class="sev {f["severity"]}">{f["severity"]}</span> {f["id"]} &middot; '
                 f'{_h(f["title"])} <span class="obj">&mdash; <code>{html.escape(f["object"])}</code></span>{acc}</h4>')
        H.append(f'<div class="sub">rule <code>{f["rule"]}</code> &middot; evidence: {f["evidence"]} &middot; '
                 f'confidence: {f["confidence"]} &middot; see <code>{html.escape(f["reference"])}</code></div>')
        H.append(f"<p>{_h(f['detail'])}</p><p><b>Recommendation:</b> {_h(f['recommendation'])}</p>")
        if f.get("review_note"):
            H.append(f"<p><b>Review note:</b> {_h(f['review_note'])}</p>")
        if d.get("redundant"):
            H.append(f'<div class="label">{def_label(d, "redundant", "Current")}</div><pre><code>'
                     + html.escape(d["redundant"] + ";") + "</code></pre>")
            H.append(f'<div class="label">{def_label(d, "covered_by", "Covered by")}</div><pre><code>'
                     + html.escape(d["covered_by"] + ";") + "</code></pre>")
        elif d.get("definition"):
            H.append(f'<div class="label">{def_label(d, "definition", "Current")}</div><pre><code>'
                     + html.escape(d["definition"] + ";") + "</code></pre>")
        elif d.get("indexes"):
            H.append('<div class="label">Current</div><pre><code>'
                     + html.escape("\n".join(x + ";" for x in d["indexes"])) + "</code></pre>")
        rows = statement_rows(d)
        if rows:
            H.append('<div class="label">Statements</div><table class="stmts"><tr><th>calls</th><th>total ms</th>'
                     '<th>mean ms</th><th>share</th><th>query</th></tr>')
            for calls, tot, mean, share, q in rows:
                sh = "" if share is None else f"{share:.1%}"
                H.append(f'<tr><td class="n">{calls:,}</td><td class="n">{tot:,.0f}</td><td class="n">{mean:,.1f}</td>'
                         f'<td class="n">{sh}</td><td class="q"><code>{html.escape(short_query(q, 300))}</code></td></tr>')
            H.append("</table>")
        if differs(f):
            H.append('<div class="sets">')
            for p in PROFILES:
                acts = profile_actions(f, p)
                H.append(f'<div class="set {p}"><div class="label">{p.capitalize()} '
                         f'<span class="pf">changes-{p}.sql</span></div><p>{_h(profile_text(f, p))}</p>')
                H += _changes_html(acts) if acts else []
                H.append("</div>")
            H.append("</div>")
        elif f["actions"]:
            H.append('<div class="label">Changes <span class="pf">same in both sets</span></div>')
            H += _changes_html(f["actions"])
        if f["needs_confirmation"]:
            H.append('<div class="label">Confirm</div><ul class="check">')
            H += [f"<li>{_h(q)}</li>" for q in f["needs_confirmation"]]
            H.append("</ul>")
        H.append("</section>")
    if groups:
        H.append("</div>")

    if rejected:
        H.append("<h2>Rejected in review (excluded from both change sets)</h2><ul>")
        H += [f"<li>{f['id']} <code>{f['rule']}</code> <code>{html.escape(f['object'])}</code>: "
              f"{_h(f.get('review_note') or 'no note')}</li>" for f in rejected]
        H.append("</ul>")
    if skipped:
        H.append("<h2>Overlapping changes (emitted once)</h2><ul>")
        H += [f"<li>{_h(x)}</li>" for x in skipped]
        H.append("</ul>")
    grouped = defaultdict(list)
    for f in live:
        for q in f["needs_confirmation"]:
            grouped[q].append(f["id"])
    if grouped:
        H.append('<h2>Questions for the customer</h2><ul class="check">')
        H += [f"<li>{_h(q)} <span class=\"sub\">({_h(', '.join(ids))})</span></li>" for q, ids in grouped.items()]
        H.append("</ul>")
    if any(f["rule"] in ("redundant-index", "unused-index") for f in live):
        H.append('<h2>Before dropping any index</h2><ul class="check">'
                 "<li>No query hint (<code>pg_hint_plan</code> <code>IndexScan(t idx)</code>) or application code names it.</li>"
                 "<li>Usage counters were collected on <b>every</b> node (they are per node) over a full business cycle.</li>"
                 "<li>It doesn't back a constraint the application relies on (checked automatically for PK/UNIQUE/FK).</li>"
                 "<li>Keep the rollback file; drop one index at a time on busy systems and watch latency.</li></ul>")
    top = doc.get("top_statements") or []
    if top:
        H.append(f"<h2>Top {len(top)} statements by total time</h2><table class=\"stmts\"><tr><th>#</th><th>calls</th>"
                 "<th>total ms</th><th>mean ms</th><th>rows</th><th>DocDB rows scanned</th><th>nodes</th><th>query</th></tr>")
        for n, st in enumerate(top, 1):
            q = short_query(st["query"], 300)
            scanned = "" if st.get("docdb_rows_scanned") is None else format(st["docdb_rows_scanned"], ",")
            H.append(f'<tr><td class="n">{n}</td><td class="n">{st["calls"]:,}</td>'
                     f'<td class="n">{st["total_time_ms"]:,.0f}</td>'
                     f'<td class="n">{st["total_time_ms"] / max(st["calls"], 1):,.1f}</td>'
                     f'<td class="n">{st["rows"]:,}</td><td class="n">{scanned}</td>'
                     f'<td class="n">{len(st.get("nodes") or [])}</td>'
                     f'<td class="q"><code>{html.escape(q)}</code></td></tr>')
        H.append("</table>")
    H.append("<footer>Generated by the yugabytedb-schema-design review (render.py). Nothing has been executed "
             "against the database.</footer>")
    H.append(f"</main><script>{HTML_JS}</script></body></html>")
    return "\n".join(H)



REPORT_FORMATS = {"html": ("report.html", render_report_html), "md": ("report.md", render_report)}


def render_all(doc, out, accepted_only=False, fmt="html"):
    """Write the report and both change sets -> {profile: ({phase: count}, manual count)}."""
    os.makedirs(out, exist_ok=True)
    findings = sorted(doc["findings"], key=lambda f: f["id"])
    name, fn = REPORT_FORMATS[fmt]
    files = [(name, lambda: fn(doc, findings, accepted_only))]
    for p in PROFILES:
        files += [(f"changes-{p}.sql", lambda p=p: render_changes(doc, findings, accepted_only, p)),
                  (f"rollback-{p}.sql", lambda p=p: render_rollback(doc, findings, accepted_only, p))]
    for name, make in files:
        with open(os.path.join(out, name), "w", encoding="utf-8") as fh:
            fh.write(make())
    # a single changes.sql / rollback.sql written by this tool: remove it, so nobody runs a stale set
    for old in ("changes.sql", "rollback.sql"):
        path = os.path.join(out, old)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                if fh.readline().startswith("-- YugabyteDB schema review:"):
                    os.remove(path)
    result = {}
    for p in PROFILES:
        by_phase, manual, _ = plan(findings, accepted_only, p)
        result[p] = ({ph: len(v) for ph, v in by_phase.items()}, len(manual))
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("findings", help="findings.json written by analyze.py (possibly edited)")
    ap.add_argument("--out", help="output directory (default: next to findings.json)")
    ap.add_argument("--accepted-only", action="store_true", help="emit only findings with status accepted")
    ap.add_argument("--format", choices=sorted(REPORT_FORMATS), default="html",
                    help="report format: html (default, self-contained report.html) or md (report.md)")
    args = ap.parse_args()
    with open(args.findings, encoding="utf-8") as fh:
        doc = json.load(fh)
    if doc.get("format") != "yb-schema-review/findings/v1":
        sys.exit("not a yb-schema-review/findings/v1 file")
    out = args.out or os.path.dirname(os.path.abspath(args.findings))
    sets = render_all(doc, out, args.accepted_only, args.format)
    for p, (phases, n_manual) in sets.items():
        print(f"changes-{p}.sql: {', '.join(f'{ph} {n}' for ph, n in phases.items()) or 'no changes'}, "
              f"{n_manual} manual")
    print(f"→ {out}/{REPORT_FORMATS[args.format][0]}, changes-{{minimal,ideal}}.sql, rollback-{{minimal,ideal}}.sql")


if __name__ == "__main__":
    main()
