"""Write PeopleCode and SQL (CSV exports or live Oracle) to .pcode and .sql files.

    python -m pcembed.extract --csv pspcmtxt.csv --ae-csv ae_sql.csv --sql-csv sqltext.csv --out data/src
    PS_DSN=host/service PS_USER=... PS_PASSWORD=... python -m pcembed.extract --oracle --out data/src
"""

import argparse
import csv
import json
import os
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

KEYS = [f"OBJECTVALUE{i}" for i in range(1, 8)]
IDS = [f"OBJECTID{i}" for i in range(1, 8)]
COLUMNS = [c for pair in zip(IDS, KEYS) for c in pair] + ["PROGSEQ", "PCTEXT"]
# OBJECTID1 values. Verify these against your own database once PeopleSoft is installed.
KINDS = {1: "record", 9: "page", 10: "component", 66: "appengine", 104: "apppackage"}
# Database type codes we can run: generic and Oracle, mapped to their preference.
DBTYPES = {"": 0, "default": 0, "2": 1, "oracle": 1}
MANIFEST = ".pcembed_manifest.json"


# AE_STMT_TYPE values. Also to be verified.
ACTIONS = {"H": "DoWhen", "W": "DoWhile", "D": "DoSelect", "N": "DoUntil", "S": "SQL"}
# SQLTYPE 1 is Application Engine SQL, which is fetched through its step instead.
SQL_KINDS = {"0": "sql", "2": "view"}
AE_QUERY = """SELECT S.AE_APPLID, S.AE_SECTION, S.AE_STEP, S.AE_STMT_TYPE, S.MARKET, S.DBTYPE,
  TO_CHAR(S.EFFDT, 'YYYY-MM-DD') AS EFFDT, S.SQLID, T.MARKET AS TEXT_MARKET, T.DBTYPE AS TEXT_DBTYPE,
  TO_CHAR(T.EFFDT, 'YYYY-MM-DD') AS TEXT_EFFDT, T.SEQNUM, T.SQLTEXT
  FROM SYSADM.PSAESTMTDEFN S JOIN SYSADM.PSSQLTEXTDEFN T ON T.SQLID = S.SQLID"""
SQL_QUERY = """SELECT SQLID, SQLTYPE, MARKET, DBTYPE, TO_CHAR(EFFDT, 'YYYY-MM-DD') AS EFFDT, SEQNUM, SQLTEXT
  FROM SYSADM.PSSQLTEXTDEFN WHERE SQLTYPE IN ('0', '2')"""


def variant_rank(market, dbtype, effdt):
    """Preference among variants (higher wins), or None if this one would never run today.

    Database type outranks market, which outranks date. Verify this against your system.
    """
    dbtype, effdt = (dbtype or "").strip().lower(), (effdt or "").strip()[:10]
    if dbtype not in DBTYPES or effdt > date.today().isoformat():
        return None
    return DBTYPES[dbtype], (market or "").strip() == "GBL", effdt


def csv_rows(path):
    csv.field_size_limit(2**31 - 1)  # sys.maxsize overflows on Windows
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            yield {k.upper(): v for k, v in row.items()}


def oracle_rows(query):
    import oracledb  # optional dependency

    oracledb.defaults.fetch_lobs = False
    with oracledb.connect(user=os.environ["PS_USER"], password=os.environ["PS_PASSWORD"],
                          dsn=os.environ["PS_DSN"]) as con, con.cursor() as cur:
        cur.execute(query)
        names = [d[0] for d in cur.description]
        for row in cur:
            yield dict(zip(names, row))


def clean(values):
    parts = [re.sub(r"[^\w$#.-]", "_", v.strip()) for v in values if v and v.strip()]
    return [p for p in parts if p not in (".", "..")]


def relative_path(object_id: int, values) -> Path:
    parts = clean(values)
    kind = KINDS.get(object_id, f"other{object_id}")
    # Application class programs end in a dummy event key, which is not part of the class path.
    if kind == "apppackage" and parts and parts[-1] == "OnExecute":
        parts = parts[:-1]
    # Drop market, database type and date so PeopleCode sits beside the step's SQL.
    if kind == "appengine" and len(parts) == 7:
        parts = [parts[0], parts[1], parts[5], parts[6]]
    *dirs, leaf = [kind, *parts]
    return Path(*dirs, leaf + ".pcode")


def extract(rows, out: Path) -> list:
    """Write PSPCMTXT rows to files and return their paths relative to `out`."""
    programs = defaultdict(list)
    for r in rows:
        key = (int(r["OBJECTID1"]), tuple((r[k] or "").strip() for k in KEYS))
        programs[key].append((int(r["PROGSEQ"]), r["PCTEXT"] or ""))
    chosen = {}  # path -> (rank, pieces)
    for (object_id, values), pieces in programs.items():
        rank = ()
        # Application Engine keys carry market, database type and date; keep one variant.
        if KINDS.get(object_id) == "appengine" and all(values):
            rank = variant_rank(values[2], values[3], values[4])
            if rank is None:
                continue
        path = relative_path(object_id, values)
        if path not in chosen or rank > chosen[path][0]:
            chosen[path] = (rank, pieces)
    for path, (_, pieces) in chosen.items():
        # Long programs span several rows; join them in sequence order.
        _write(out / path, pieces)
    return [path.as_posix() for path in chosen]


def _write(path: Path, pieces):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(text for _, text in sorted(pieces)), encoding="utf-8")


def extract_sql(rows, out: Path) -> list:
    """Rows from AE_QUERY or SQL_QUERY. Writes one variant of each statement."""
    # statement -> (statement rank, SQLID, text rank) -> pieces
    variants = defaultdict(lambda: defaultdict(list))
    for r in rows:
        rank = variant_rank(r["MARKET"], r["DBTYPE"], r["EFFDT"])
        sqlid, text_rank = r["SQLID"], ()
        if "AE_APPLID" in r:
            action = r["AE_STMT_TYPE"].strip()
            names = ["appengine", r["AE_APPLID"], r["AE_SECTION"], r["AE_STEP"],
                     ACTIONS.get(action, f"Stmt_{action}")]
            text_rank = variant_rank(r["TEXT_MARKET"], r["TEXT_DBTYPE"], r["TEXT_EFFDT"])
        else:
            names = [SQL_KINDS[str(r["SQLTYPE"]).strip()], sqlid]
        if rank is None or text_rank is None:
            continue
        # SQLID is part of the key so rows from two statements are never joined.
        variants[tuple(clean(names))][(rank, sqlid, text_rank)].append((int(r["SEQNUM"]), r["SQLTEXT"] or ""))
    written = []
    for (*dirs, leaf), found in variants.items():
        path = Path(*dirs, leaf + ".sql")
        _write(out / path, found[max(found)])
        written.append(path.as_posix())
    return written


def sync(out: Path, source: str, written: list):
    """Delete files an earlier run of `source` wrote that this run did not."""
    manifest = out / MANIFEST
    state = json.loads(manifest.read_text()) if manifest.exists() else {}
    if not written:  # more likely a failed export than an empty system
        print(f"warning: no {source} rows; earlier files left in place")
        return
    current = set(written).union(*(v for k, v in state.items() if k != source))
    root = out.resolve()
    for rel in set(state.get(source, [])) - current:
        path = (out / rel).resolve()
        if root in path.parents:
            path.unlink(missing_ok=True)
    state[source] = sorted(written)
    manifest.write_text(json.dumps(state))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", help="CSV export of PSPCMTXT with a header row")
    source.add_argument("--oracle", action="store_true")
    ap.add_argument("--ae-csv", help="CSV export of AE_QUERY (with --csv)")
    ap.add_argument("--sql-csv", help="CSV export of SQL_QUERY (with --csv)")
    ap.add_argument("--out", default="data/src", type=Path)
    args = ap.parse_args()
    query = f"SELECT {', '.join(COLUMNS)} FROM SYSADM.PSPCMTXT"
    written = extract(csv_rows(args.csv) if args.csv else oracle_rows(query), args.out)
    sync(args.out, "pcode", written)
    print(f"{len(written)} PeopleCode programs written to {args.out}")
    for source, path, sql in (("ae_sql", args.ae_csv, AE_QUERY), ("sql", args.sql_csv, SQL_QUERY)):
        if args.oracle or path:
            written = extract_sql(oracle_rows(sql) if args.oracle else csv_rows(path), args.out)
            sync(args.out, source, written)
            print(f"{len(written)} {source} statements written")


if __name__ == "__main__":
    main()
