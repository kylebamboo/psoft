# PeopleCode search

Parse PeopleCode and SQL, cut it into chunks, embed with a local Qwen3 model, search from SQLite.

```sh
source .venv/bin/activate          # Python 3.12; pip install -r requirements.txt
python -m pcembed.index build samples
python -m pcembed.index search "which code writes JOB.LOCATION?" --code
python -m pcembed.index eval eval/questions.jsonl
python -m unittest
```

| File | Does |
|---|---|
| `pcembed/extract.py` | PeopleCode, AE SQL, SQL objects and views (CSV or Oracle) to `.pcode`/`.sql` files |
| `pcembed/chunker.py` | One chunk per function/method/event body or SQL statement, plus reads, writes, tables, calls |
| `pcembed/index.py` | SQLite storage, vectors + FTS5 keyword search, evaluation |

The index starts its own `llama-server` on port 8091. Override with `PC_EMBED_MODEL` and `PC_EMBED_PORT`.
Whatever already answers on that port is used as is, so keep it the same model.

Everything in `samples/` is made up.

**Do not commit real PeopleSoft code**, delivered or custom, or questions that describe it. Keep exports
and extracted files under `data/`, and real test questions in `eval/private_questions.jsonl`.

## With a real PeopleSoft database

```sh
pip install oracledb
PS_DSN=host/service PS_USER=readonly PS_PASSWORD=... python -m pcembed.extract --oracle --out data/src
python -m pcembed.index --db data/real.db build data/src
```

Re-extracting into the same `--out` deletes files an earlier run wrote that are gone from the database.

## Not yet verified

- `KINDS` (the `OBJECTID1` mapping) and the folder layout in `extract.py`, against a real `PSPCMTXT`.
  Component and Application Engine keys may differ from the samples.
- How `extract.py` chooses among variants: generic or Oracle only, nothing dated in the future, then
  database type over market over date.
- `antlr4-python3-runtime` must stay at 4.12.0 to match the generated parser.
- `ACTIONS` (AE action types) and the AE/SQL queries in `extract.py`.
- The samples are made up and the eval questions were written alongside them, so scores only show the
  pipeline works.

## Known gaps

- The grammar rejects `+=`, `-=`, `|=`, `create ShortName()` and `protected` instance variables; `_mask`
  in `chunker.py` works around them. Other gaps may show up on real code: check `parse_failures.log`,
  written beside the database.
- No program-level chunk: step order, Call Section actions and state records are not indexed.
- SQL table detection is regex-based, not a SQL parser.
- `SQLExec` output variables that are record fields are counted as reads, not writes.
- Fields reached through long rowset chains are not listed in reads/writes (keyword search still finds them).
- Parsing and embedding are incremental by content, but every build re-parses all files.
