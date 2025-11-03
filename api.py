import os
import re
import time
from datetime import datetime
from typing import Optional

import duckdb
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv
from litellm import completion
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse


# --- init ---
load_dotenv()
DB_PATH = os.getenv("DUCKDB_PATH", "./demo.duckdb")
con = duckdb.connect(DB_PATH)

# seed demo table (idempotent)
con.execute("""
CREATE TABLE IF NOT EXISTS sales AS
SELECT * FROM (
    SELECT range AS id,
           (range % 5) AS product_id,
           10 + (range % 7) AS qty
    FROM range(0, 200)
)
""")

app = FastAPI(title="DW Agent MVP", version="0.0.2")
_SELECT_ONLY = re.compile(r"^\s*select\b", re.IGNORECASE)
app.mount("/web", StaticFiles(directory="web"), name="web")

class SqlIn(BaseModel):
    q: str
    limit: int | None = 200

# --- schema ---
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

# --- query log ---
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

con.execute("""
CREATE TABLE IF NOT EXISTS _memory (
  ts TIMESTAMP,
  question TEXT,
  proposed_sql TEXT,
  executed_sql TEXT,
  ok BOOLEAN,
  ms DOUBLE
)
""")

@app.post("/sql")
def run_sql(body: SqlIn):
    q = (body.q or "").strip().rstrip(";")
    if not _SELECT_ONLY.match(q):
        raise HTTPException(status_code=400, detail="Only SELECT queries are allowed.")
    lim = min(max((body.limit or 200), 1), 1000)
    wrapped = f"SELECT * FROM ({q}) AS _q LIMIT {lim}"

    # preflight
    try:
        con.execute(f"EXPLAIN {wrapped}").fetchall()
    except Exception as e:
        con.execute(
            "INSERT INTO _query_log VALUES (?, ?, ?, ?, ?, ?)",
            [datetime.now(), q, False, 0, 0.0, str(e)]
        )
        raise HTTPException(status_code=400, detail=f"Explain failed: {e}")

    # execute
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

        con.execute("""
        UPDATE _memory
        SET executed_sql = ?, ok = TRUE, ms = ?
        WHERE proposed_sql = ? AND executed_sql IS NULL
        """, [q, ms, q])

        return {"columns": cols, "rows": rows, "limit": lim, "ms": round(ms, 2)}
    except Exception as e:
        ms = (time.perf_counter() - t0) * 1000.0
        con.execute(
            "INSERT INTO _query_log VALUES (?, ?, ?, ?, ?, ?)",
            [datetime.now(), q, False, 0, ms, str(e)]
        )
        
        con.execute("""
        UPDATE _memory
        SET executed_sql = ?, ok = FALSE, ms = ?
        WHERE proposed_sql = ? AND executed_sql IS NULL
        """, [q, ms, q])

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

# --- schema search (token Jaccard) ---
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
    bag = {card["table"].lower()}
    for c in card["columns"]:
        bag.add(c["name"].lower())
        bag.add(c["type"].lower())
    inter = len(q_tokens & bag)
    denom = len(q_tokens | bag) or 1
    return inter / denom

@app.get("/schema/search")
def schema_search(q: str = "", k: int = 5):
    q_tokens = set(tok.lower() for tok in _token.findall(q or ""))
    cards = _schema_cards()
    ranked = sorted(
        [{"score": _score(c, q_tokens), **c} for c in cards],
        key=lambda x: x["score"],
        reverse=True
    )
    return ranked[: max(1, min(k, 20))]

# --- QoL ---
@app.get("/health")
def health():
    try:
        con.execute("SELECT 1").fetchall()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/version")
def version():
    return {"app": app.title, "version": app.version}

@app.get("/memory/recent")
def memory_recent(n: int = 50):
    n = min(max(n,1), 200)
    res = con.execute(f"""
        SELECT ts, question, proposed_sql, executed_sql, ok, ms
        FROM _memory ORDER BY ts DESC LIMIT {n}
    """).fetchall()
    cols = [d[0] for d in con.description]
    return {"columns": cols, "rows": res}

@app.get("/")
def root():
    return RedirectResponse(url="/web/index.html")

def shortlist_schema(q: str, k: int = 4):
    tokens = set(tok.lower() for tok in _token.findall(q or ""))
    cards = _schema_cards()
    ranked = sorted(
        [{"score": _score(c, tokens), **c} for c in cards],
        key=lambda x: x["score"],
        reverse=True
    )
    return ranked[: max(1, min(k, 10))]

_SQL_BLOCK = re.compile(
    r"(?is)"                  # ignore case + dot matches newline
    r"(?:```(?:sql)?\s*)?"    # optional ``` or ```sql fence
    r"(\bselect\b[\s\S]*?)"   # capture from first SELECT ...
    r"(?:```|$)"              # ... until closing fence or end
)

def extract_sql(text: str) -> str:
    if not text:
        return ""
    # common markdown fence strip
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        # drop leading "sql" token if present
        if text.lower().startswith("sql"):
            text = text[3:].lstrip()
    # pull first SELECT block
    m = _SQL_BLOCK.search(text)
    return (m.group(1).strip().rstrip(";") if m else "").strip()

#---- input model below, change to OpenAI in future? ----

class NLQIn(BaseModel):
    question: str
    k: int | None = 4
    max_rows: int | None = 200

@app.post("/propose_sql")
def propose_sql(body: NLQIn):
    cards = shortlist_schema(body.question, body.k or 4)

    # Build strict prompt
    schema_snippets = []
    for c in cards:
        cols = ", ".join(f"{col['name']} {col['type']}" for col in c["columns"])
        schema_snippets.append(f"TABLE {c['table']}({cols})")
    schema_txt = "\n".join(schema_snippets)

    system = (
        "You write ONLY ANSI SQL SELECT statements for DuckDB.\n"
        "Rules:\n"
        "1) Use ONLY the tables/columns provided.\n"
        "2) SELECT-only; no CREATE/UPDATE/DELETE/INSERT; no CTEs that reference unknown tables.\n"
        "3) Use explicit table names; avoid SELECT *; include column aliases.\n"
        "4) Return JUST the SQL, no prose."
    )
    user = (
        f"Schema:\n{schema_txt}\n\n"
        f"Task: Write a single SELECT answering:\n{body.question}\n"
        f"Output at most {min(max(body.max_rows or 200,1),1000)} rows.\n"
        "If impossible with given schema, return: SELECT 1 AS note, 'insufficient schema' AS reason;"
    )

    # Call model
    resp = completion(
        model=os.getenv("LITELLM_MODEL", "ollama/llama3.1:8b"),
        messages=[{"role":"system","content":system},{"role":"user","content":user}],
        api_base=os.getenv("LITELLM_API_BASE", None)
    )
    raw = resp.choices[0].message["content"]
    sql = extract_sql(raw)
    if not _SELECT_ONLY.match(sql):
        # optional: log raw for debugging
        con.execute("""
            CREATE TABLE IF NOT EXISTS _proposals (ts TIMESTAMP, question TEXT, raw TEXT)
        """)
        con.execute("INSERT INTO _proposals VALUES (?, ?, ?)", [datetime.now(), body.question, str(raw)[:2000]])
        raise HTTPException(status_code=400, detail="Model did not return a clean SELECT. (stripped fences/prose and still failed)")

    # Guard 2: whitelist tables/cols
    allowed_tables = {c["table"].lower() for c in cards}
    tokens = set(tok.lower() for tok in _token.findall(sql))
    referenced_tables = {t for t in tokens if t in allowed_tables}
    if not referenced_tables.issubset(allowed_tables):
        raise HTTPException(status_code=400, detail="SQL references tables outside shortlist.")

    # Guard 3: EXPLAIN preflight
    lim = min(max((body.max_rows or 200),1),1000)
    wrapped = f"SELECT * FROM ({sql.rstrip(';')}) AS _q LIMIT {lim}"
    try:
        con.execute(f"EXPLAIN {wrapped}").fetchall()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Explain failed: {e}")

    con.execute("INSERT INTO _memory VALUES (?, ?, ?, ?, ?, ?)",
            [datetime.now(), body.question, sql, None, None, None])

    return {"proposed_sql": sql, "shortlist": [c["table"] for c in cards], "limit": lim}    