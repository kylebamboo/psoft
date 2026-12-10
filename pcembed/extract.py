"""Write PeopleCode and SQL (CSV exports or live Oracle) to .pcode and .sql files.

    python -m pcembed.extract --csv pspcmtxt.csv --ae-csv ae_sql.csv --sql-csv sqltext.csv --out data/src
    PS_DSN=host/service PS_USER=... PS_PASSWORD=... python -m pcembed.extract --oracle --out data/src
"""

import argparse
import csv
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

KEYS = [f"OBJECTVALUE{i}" for i in range(1, 8)]
IDS = [f"OBJECTID{i}" for i in range(1, 8)]
COLUMNS = [c for pair in zip(IDS, KEYS) for c in pair] + ["PROGSEQ", "PCTEXT"]
# OBJECTID1 values. Verify these against your own database once PeopleSoft is installed.
KINDS = {1: "record", 9: "page", 10: "component", 66: "appengine", 104: "apppackage"}


# AE_STMT_TYPE values. Also to be verified.
ACTIONS = {"H": "DoWhen", "W": "DoWhile", "D": "DoSelect", "N": "DoUntil", "S": "SQL"}
# SQLTYPE 1 is Application Engine SQL, which is fetched through its step instead.
SQL_KINDS = {"0": "sql", "2": "view"}
AE_QUERY = """SELECT S.AE_APPLID, S.AE_SECTION, S.AE_STEP, S.AE_STMT_TYPE, T.MARKET, T.DBTYPE,
  TO_CHAR(T.EFFDT, 'YYYY-MM-DD') AS EFFDT, T.SEQNUM, T.SQLTEXT
  FROM SYSADM.PSAESTMTDEFN S JOIN SYSADM.PSSQLTEXTDEFN T ON T.SQLID = S.SQLID"""
SQL_QUERY = """SELECT SQLID, SQLTYPE, MARKET, DBTYPE, TO_CHAR(EFFDT, 'YYYY-MM-DD') AS EFFDT, SEQNUM, SQLTEXT
  FROM SYSADM.PSSQLTEXTDEFN WHERE SQLTYPE IN ('0', '2')"""


def csv_rows(path):
    csv.field_size_limit(sys.maxsize)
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


def extract(rows, out: Path) -> int:
    programs = defaultdict(list)
    for r in rows:
        key = (int(r["OBJECTID1"]), tuple((r[k] or "").strip() for k in KEYS))
        programs[key].append((int(r["PROGSEQ"]), r["PCTEXT"] or ""))
    for (object_id, values), pieces in programs.items():
        path = out / relative_path(object_id, values)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Long programs span several rows; join them in sequence order.
        path.write_text("".join(text for _, text in sorted(pieces)), encoding="utf-8")
    return len(programs)


def extract_sql(rows, out: Path) -> int:
    """Rows from AE_QUERY or SQL_QUERY. Keeps one variant of each statement."""
    variants = defaultdict(lambda: defaultdict(list))
    for r in rows:
        dbtype = (r["DBTYPE"] or "").strip()
        if dbtype not in ("", "2"):  # generic or Oracle only
            continue
        if "AE_APPLID" in r:
            action = r["AE_STMT_TYPE"].strip()
            names = ["appengine", r["AE_APPLID"], r["AE_SECTION"], r["AE_STEP"],
                     ACTIONS.get(action, f"Stmt_{action}")]
        else:
            names = [SQL_KINDS[str(r["SQLTYPE"]).strip()], r["SQLID"]]
        rank = (r["EFFDT"], dbtype, (r["MARKET"] or "").strip() == "GBL")
        variants[tuple(clean(names))][rank].append((int(r["SEQNUM"]), r["SQLTEXT"] or ""))
    for (*dirs, leaf), found in variants.items():
        path = out / Path(*dirs, leaf + ".sql")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(text for _, text in sorted(found[max(found)])), encoding="utf-8")
    return len(variants)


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
    count = extract(csv_rows(args.csv) if args.csv else oracle_rows(query), args.out)
    print(f"{count} PeopleCode programs written to {args.out}")
    for path, sql in ((args.ae_csv, AE_QUERY), (args.sql_csv, SQL_QUERY)):
        if args.oracle or path:
            count = extract_sql(oracle_rows(sql) if args.oracle else csv_rows(path), args.out)
            print(f"{count} SQL statements written")


if __name__ == "__main__":
    main()
