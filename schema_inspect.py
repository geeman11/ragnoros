import duckdb
import os
from dotenv import load_dotenv

load_dotenv()
db_path = os.getenv("DUCKDB_PATH", "./demo.duckdb")
con = duckdb.connect(db_path)

def list_schema():
    tables = con.execute("SHOW TABLES").fetchall()
    for (table_name,) in tables:
        print(f"\nTable: {table_name}")
        cols = con.execute(f"DESCRIBE {table_name}").fetchall()
        for col in cols:
            print(f"  {col[0]} ({col[1]})")

if __name__ == "__main__":
    list_schema()