"""Index .pcode and .sql files into SQLite and search them (vectors + BM25).

    python -m pcembed.index build samples
    python -m pcembed.index search "where do we default the location?"
    python -m pcembed.index eval eval/questions.jsonl
"""

import argparse
import atexit
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from .chunker import chunk_source

MODEL = Path(os.environ.get("PC_EMBED_MODEL", "~/models/Qwen3-Embedding-0.6B-Q8_0.gguf")).expanduser()
PORT = int(os.environ.get("PC_EMBED_PORT", "8091"))
URL = f"http://127.0.0.1:{PORT}"
QUERY_PREFIX = "Instruct: Given a question about PeopleSoft, retrieve the PeopleCode that answers it\nQuery: "
STOPWORDS = set("a an and are as at be by do does for from how i in is it of on or the their this to we "
                "what when where which who with code peoplecode".split())

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY, path TEXT, location TEXT, kind TEXT, name TEXT,
  start_line INT, end_line INT, code TEXT, refs TEXT, parse_ok INT, hash TEXT, model TEXT, vec BLOB);
CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(text);
"""


def connect(db):
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    return con


def _healthy():
    try:
        with urllib.request.urlopen(URL + "/health", timeout=2) as r:
            return r.status == 200
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return False


def ensure_server(log_dir=Path("data")):
    """Use an embedding server already on PORT, or start one for the life of this process."""
    if _healthy():
        return
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "llama-embed.log"
    log = open(log_path, "w")
    proc = subprocess.Popen(
        ["llama-server", "-m", str(MODEL), "--embedding", "--pooling", "last", "--host", "127.0.0.1",
         "--port", str(PORT), "-c", "8192", "-b", "8192", "-ub", "8192", "-np", "1", "-ngl", "99"],
        stdout=log, stderr=log)
    atexit.register(proc.terminate)
    for _ in range(120):
        if proc.poll() is not None:
            sys.exit(f"llama-server exited; see {log_path}")
        if _healthy():
            return
        time.sleep(0.5)
    sys.exit(f"llama-server did not become ready; see {log_path}")


def embed(text: str) -> np.ndarray:
    # A very dense chunk can exceed the context window, so shorten and retry.
    while True:
        req = urllib.request.Request(URL + "/v1/embeddings", json.dumps({"input": text}).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                vec = np.array(json.load(r)["data"][0]["embedding"], dtype=np.float32)
            return vec / np.linalg.norm(vec)
        except urllib.error.HTTPError as e:
            if e.code not in (400, 500) or len(text) < 1000:
                raise
            text = text[: len(text) * 3 // 4]


def _chunk_file(job):
    path, rel = job
    try:
        chunks, errors = chunk_source(Path(path).read_text(encoding="utf-8", errors="replace"), rel)
        return rel, chunks, errors
    except Exception as e:  # one bad program must not stop a 90k run
        return rel, None, [repr(e)]


def build(con, src: Path, workers: int, log_dir: Path):
    files = [(str(p), p.relative_to(src).as_posix()) for p in sorted(src.rglob("*")) if p.suffix in (".pcode", ".sql")]
    if not files:
        sys.exit(f"no .pcode or .sql files under {src}")
    ensure_server(log_dir)
    failed, new = [], 0
    known = {row[0] for row in con.execute("SELECT DISTINCT path FROM chunks")}
    with ProcessPoolExecutor(workers) as pool:
        for n, (rel, chunks, errors) in enumerate(pool.map(_chunk_file, files, chunksize=8), 1):
            if errors:
                failed.append(f"{rel}: {errors[0]}")
            if chunks is None:
                continue
            old = dict(con.execute("SELECT hash, vec FROM chunks WHERE path=? AND model=?", (rel, MODEL.name)))
            _delete(con, rel)
            for c in chunks:
                text = c.embed_text()
                digest = hashlib.sha256(text.encode()).hexdigest()
                vec = old.get(digest)
                if vec is None:
                    vec, new = embed(text).tobytes(), new + 1
                cur = con.execute(
                    "INSERT INTO chunks(path,location,kind,name,start_line,end_line,code,refs,parse_ok,hash,model,vec)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (c.path, c.location, c.kind, c.name, c.start_line, c.end_line, c.code,
                     json.dumps(c.refs), c.parse_ok, digest, MODEL.name, vec))
                con.execute("INSERT INTO fts(rowid, text) VALUES(?, ?)", (cur.lastrowid, text))
            if n % 100 == 0:
                con.commit()
                print(f"{n}/{len(files)} files", flush=True)
    for rel in known - {rel for _, rel in files}:  # programs removed since the last build
        _delete(con, rel)
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    print(f"{len(files)} files, {total} chunks ({new} newly embedded), {len(failed)} parse failures")
    failures = log_dir / "parse_failures.log"
    failures.unlink(missing_ok=True)  # never leave an earlier run's list behind
    if failed:
        failures.parent.mkdir(parents=True, exist_ok=True)
        failures.write_text("\n".join(failed) + "\n")
        print(f"see {failures}")


def _delete(con, rel):
    con.execute("DELETE FROM fts WHERE rowid IN (SELECT id FROM chunks WHERE path=?)", (rel,))
    con.execute("DELETE FROM chunks WHERE path=?", (rel,))


def keyword_query(q: str) -> str:
    """FTS5 query: dotted/underscored names become phrases, other words are OR-ed."""
    terms = []
    for word in re.findall(r"[A-Za-z0-9_.:%&]+", q):
        parts = re.findall(r"[A-Za-z0-9]+", word)
        if parts and word.lower().strip(".:") not in STOPWORDS:
            terms.append('"' + " ".join(parts) + '"')
    return " OR ".join(terms)


class Searcher:
    def __init__(self, con, log_dir=Path("data")):
        rows = con.execute("SELECT id, vec FROM chunks WHERE model=?", (MODEL.name,)).fetchall()
        if not rows:
            sys.exit("index is empty for this model; run build first")
        self.con, self.log_dir, self.ready = con, log_dir, False
        self.ids = np.array([r[0] for r in rows])
        self.matrix = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])

    def rank(self, query: str, mode: str = "hybrid", depth: int = 50):
        vector, keyword = [], []
        if mode in ("hybrid", "vector"):
            if not self.ready:
                ensure_server(self.log_dir)
                self.ready = True
            scores = self.matrix @ embed(QUERY_PREFIX + query)
            vector = [int(i) for i in self.ids[np.argsort(-scores)[:depth]]]
        match = keyword_query(query)
        if mode in ("hybrid", "keyword") and match:
            keyword = [r[0] for r in self.con.execute(
                "SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY bm25(fts) LIMIT ?", (match, depth))]
        fused = {}  # reciprocal rank fusion
        for ranking in (vector, keyword):
            for position, chunk_id in enumerate(ranking):
                fused[chunk_id] = fused.get(chunk_id, 0) + 1 / (60 + position + 1)
        return sorted(fused, key=fused.get, reverse=True)

    def row(self, chunk_id):
        return self.con.execute("SELECT path,location,kind,name,start_line,end_line,code FROM chunks WHERE id=?",
                                (chunk_id,)).fetchone()


def evaluate(searcher, questions: Path):
    cases = [json.loads(line) for line in questions.read_text().splitlines() if line.strip()]
    for mode in ("keyword", "vector", "hybrid"):
        ranks = []
        for case in cases:
            found = None
            for position, chunk_id in enumerate(searcher.rank(case["q"], mode), 1):
                path, _, _, name, *_ = searcher.row(chunk_id)
                if path == case["path"] and case.get("name") in (None, name):
                    found = position
                    break
            ranks.append(found)
        n = len(cases)
        at = lambda k: sum(1 for r in ranks if r and r <= k) / n
        mrr = sum(1 / r for r in ranks if r) / n
        print(f"{mode:8} n={n}  recall@1={at(1):.2f}  recall@5={at(5):.2f}  mrr={mrr:.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="data/peoplecode.db")
    sub = ap.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("src", type=Path)
    b.add_argument("--workers", type=int, default=8)
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("-k", type=int, default=5)
    s.add_argument("--mode", choices=("hybrid", "vector", "keyword"), default="hybrid")
    s.add_argument("--code", action="store_true", help="print the matching code")
    e = sub.add_parser("eval")
    e.add_argument("questions", type=Path)
    args = ap.parse_args()

    con = connect(args.db)
    log_dir = Path(args.db).parent
    if args.command == "build":
        return build(con, args.src, args.workers, log_dir)
    searcher = Searcher(con, log_dir)
    if args.command == "eval":
        return evaluate(searcher, args.questions)
    for position, chunk_id in enumerate(searcher.rank(args.query, args.mode)[: args.k], 1):
        path, location, kind, name, start, end, code = searcher.row(chunk_id)
        print(f"{position}. {location} | {kind} {name} | {path}:{start}-{end}")
        if args.code:
            print(code.rstrip() + "\n")


if __name__ == "__main__":
    main()
