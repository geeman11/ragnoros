import os, re, sys
import duckdb
from dotenv import load_dotenv
from tabulate import tabulate

load_dotenv()
db_path = os.getenv("DUCKDB_PATH", "./demo.duckdb")
con = duckdb.connect(db_path)

# Seed once (safe, idempotent)
con.execute("""
CREATE TABLE IF NOT EXISTS sales AS
SELECT * FROM (
    SELECT range AS id,
           (range % 5) AS product_id,
           10 + (range % 7) AS qty
    FROM range(0, 200)
)
""")

_ALWD = re.compile(r"^\s*select\b", re.IGNORECASE)

def safe_select(sql: str, limit: int = 200):
    if not _ALWD.match(sql):
        raise ValueError("Only SELECT queries are allowed.")
    sql_wrapped = f"SELECT * FROM ({sql.rstrip(';')}) AS _q LIMIT ?"
    res = con.execute(sql_wrapped, [limit])
    rows = res.fetchall()
    cols = [d[0] for d in res.description]
    print(tabulate(rows, headers=cols, tablefmt="github"))

if __name__ == "__main__":
    # If user passes a query, run it. Otherwise use a default demo query.
    q = " ".join(sys.argv[1:]).strip() or """
        SELECT product_id, SUM(qty) AS total_qty
        FROM sales
        GROUP BY 1
        ORDER BY total_qty DESC
    """
    safe_select(q, limit=100)