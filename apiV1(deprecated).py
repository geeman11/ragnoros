import os, re
import duckdb
import time
import re
from datetime import datetime
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv
from typing import Optional
from typing import List

load_dotenv()
DB_PATH = os.getenv("DUCKDB_PATH", "./demo.duckdb")
con = duckdb.connect(DB_PATH)

# Seed once (idempotent)
con.execute("""
CREATE TABLE IF NOT EXISTS sales AS
SELECT * FROM (
    SELECT range AS id,
           (range % 5) AS product_id,
           10 + (range % 7) AS qty
    FROM range(0, 200)
)
""")

app = FastAPI(title="DW Agent MVP", version="0.0.1")
_SELECT_ONLY = re.compile(r"^\s*select\b", re.IGNORECASE)

class SqlIn(BaseModel):
    q: str
    limit: int | None = 200  # server caps anyway

@app.get("/schema")
def schema():
    tables = con.execute("SHOW TABLES").fetchall()
    out = []
    for (t,) in tables:
        cols = con.execute(f"DESCRIBE {t}").fetchall()
        out.append({
            "table": t,
            "columns": [{"name": c[0], "type": c[1]} for c in cols]
        })
    return out

# --- create a tiny log table once ---
con.execute("""
CREATE TABLE IF NOT EXISTS _query_log (
  ts TIMESTAMP,
  sql TEXT,
  ok BOOLEAN,
  rows INTEGER,
  ms DOUBLE,
  err TEXT
)
""")

@app.post("/sql")
def run_sql(body: SqlIn):
    q = body.q.strip().rstrip(";")
    if not _SELECT_ONLY.match(q):
        raise HTTPException(status_code=400, detail="Only SELECT queries are allowed.")

    # server-side clamp
    lim = min(max((body.limit or 200), 1), 1000)
    wrapped = f"SELECT * FROM ({q}) AS _q LIMIT {lim}"

    # 1) Pre-flight: EXPLAIN (logical only)
    try:
        con.execute(f"EXPLAIN {wrapped}").fetchall()  # raises if invalid
    except Exception as e:
        con.execute(
            "INSERT INTO _query_log VALUES (?, ?, ?, ?, ?, ?)",
            [datetime.now(), q, False, 0, 0.0, str(e)]
        )
        raise HTTPException(status_code=400, detail=f"Explain failed: {e}")

    # 2) Execute and time
    t0 = time.perf_counter()
    try:
        res = con.execute(wrapped)
        cols = [d[0] for d in res.description]
        rows = res.fetchall()
        ms = (time.perf_counter() - t0) * 1000.0

        con.execute(
            "INSERT INTO _query_log VALUES (?, ?, ?, ?, ?, ?)",
            [datetime.now(), q, True, len(rows), ms, None]
        )
        return {"columns": cols, "rows": rows, "limit": lim, "ms": round(ms, 2)}
    except Exception as e:
        ms = (time.perf_counter() - t0) * 1000.0
        con.execute(
            "INSERT INTO _query_log VALUES (?, ?, ?, ?, ?, ?)",
            [datetime.now(), q, False, 0, ms, str(e)]
        )
        raise HTTPException(status_code=400, detail=str(e))
    
@app.get("/logs")
def logs(n: Optional[int] = 50):
    n = min(max(n or 50, 1), 500)
    res = con.execute(f"""
        SELECT * FROM _query_log
        ORDER BY ts DESC
        LIMIT {n}
    """).fetchall()
    cols = [d[0] for d in con.description]
    return {"columns": cols, "rows": res}

_token = re.compile(r"[A-Za-z0-9_]+")

def _schema_cards():
    tables = con.execute("SHOW TABLES").fetchall()
    out = []
    for (t,) in tables:
        cols = con.execute(f"DESCRIBE {t}").fetchall()
        out.append({
            "table": t,
            "columns": [{"name": c[0], "type": c[1]} for c in cols]
        })
    return out

def _score(card, q_tokens: set[str]) -> float:
    bag = set()
    bag.add(card["table"].lower())
    for c in card["columns"]:
        bag.add(c["name"].lower())
        bag.add(c["type"].lower())
    # simple Jaccard-like score
    inter = len(q_tokens & bag)
    denom = len(q_tokens | bag) or 1
    return inter / denom

@app.get("/schema/search")
def schema_search(q: str, k: int = 5):
    q_tokens = set(tok.lower() for tok in _token.findall(q))
    cards = _schema_cards()
    ranked = sorted(
        [{"score": _score(c, q_tokens), **c} for c in cards],
        key=lambda x: x["score"],
        reverse=True
    )
    return ranked[: max(1, min(k, 20))]