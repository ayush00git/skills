"""Read-only access to Oracle, SQL Server, MySQL, PostgreSQL and SQLite with one interface.

connect(record)                      open a connection
list_tables(conn, record)            [{"schema", "name", "columns": [{"name", "type"}]}]
read_rows(conn, record, table, n)    (column names, first n rows as JSON-ready lists)

Only SELECT statements are sent, and only for tables that list_tables returned.
"""
import base64
import datetime
import decimal
import ssl
import uuid

CONNECT_TIMEOUT = 10
QUERY_TIMEOUT = 20
MAX_CELL = 4000
PORTS = {"postgresql": 5432, "mysql": 3306, "sqlserver": 1433, "oracle": 1521}
ENGINES = (*PORTS, "sqlite")

INFORMATION_SCHEMA = """
SELECT c.table_schema, c.table_name, c.column_name, c.data_type
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE c.table_schema NOT IN ({system})
ORDER BY c.table_schema, c.table_name, c.ordinal_position"""

COLUMNS = {
    "postgresql": INFORMATION_SCHEMA.format(system="'information_schema', 'pg_catalog'"),
    "mysql": INFORMATION_SCHEMA.format(system="'information_schema', 'mysql', 'performance_schema', 'sys'"),
    "sqlserver": INFORMATION_SCHEMA.format(system="'INFORMATION_SCHEMA', 'sys'")
        .replace("information_schema.columns", "INFORMATION_SCHEMA.COLUMNS")
        .replace("information_schema.tables", "INFORMATION_SCHEMA.TABLES")
        .replace("c.table_schema", "c.TABLE_SCHEMA").replace("t.table_schema", "t.TABLE_SCHEMA")
        .replace("c.table_name", "c.TABLE_NAME").replace("t.table_name", "t.TABLE_NAME")
        .replace("c.column_name", "c.COLUMN_NAME").replace("c.data_type", "c.DATA_TYPE")
        .replace("c.ordinal_position", "c.ORDINAL_POSITION"),
    "oracle": """
SELECT c.owner, c.table_name, c.column_name, c.data_type
FROM all_tab_columns c JOIN all_users u ON u.username = c.owner
WHERE u.oracle_maintained = 'N' AND c.table_name NOT LIKE 'BIN$%'
ORDER BY c.owner, c.table_name, c.column_id""",
}


def connect(record):
    """record: engine, host, port, database, username, password, tls; or engine "sqlite" and path."""
    engine = record["engine"]
    tls = bool(record.get("tls"))
    if engine == "sqlite":
        import sqlite3
        from urllib.parse import quote
        conn = sqlite3.connect(f"file:{quote(record['path'])}?mode=ro", uri=True, timeout=CONNECT_TIMEOUT)
        conn.text_factory = lambda b: b.decode("utf-8", "replace")
        conn.execute("PRAGMA query_only = ON")
        return conn
    host, port, database = record["host"], int(record["port"]), record["database"]
    user, password = record["username"], record["password"]
    if engine == "postgresql":
        import psycopg
        extra = {"sslmode": "verify-full", "sslrootcert": "system"} if tls else {}
        conn = psycopg.connect(host=host, port=port, dbname=database, user=user, password=password,
                               connect_timeout=CONNECT_TIMEOUT, options=f"-c statement_timeout={QUERY_TIMEOUT * 1000}", **extra)
        conn.read_only = True
        return conn
    if engine == "mysql":
        import pymysql
        extra = {"ssl": ssl.create_default_context()} if tls else {}
        conn = pymysql.connect(host=host, port=port, database=database, user=user, password=password, charset="utf8mb4",
                               connect_timeout=CONNECT_TIMEOUT, read_timeout=QUERY_TIMEOUT, write_timeout=QUERY_TIMEOUT, **extra)
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
        return conn
    if engine == "sqlserver":
        import pytds
        extra = {"cafile": ssl.get_default_verify_paths().openssl_cafile, "validate_host": True} if tls else {}
        # SQL Server has no read-only transactions: only the SELECTs of this module are sent
        return pytds.connect(dsn=host, port=port, database=database, user=user, password=password, readonly=True,
                             login_timeout=CONNECT_TIMEOUT, timeout=QUERY_TIMEOUT, **extra)
    if engine == "oracle":
        import oracledb
        oracledb.defaults.fetch_lobs = False
        conn = oracledb.connect(user=user, password=password, host=host, port=port, service_name=database,
                                protocol="tcps" if tls else "tcp", tcp_connect_timeout=CONNECT_TIMEOUT)
        conn.call_timeout = QUERY_TIMEOUT * 1000
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
        return conn
    raise ValueError(f"engine must be one of {', '.join(ENGINES)}")


def fetch(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return [d[0] for d in cur.description], cur.fetchall()
    finally:
        cur.close()


def list_tables(conn, record):
    if record["engine"] == "sqlite":
        _, names = fetch(conn, "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name")
        rows = [("", name, c[1], c[2]) for (name,) in names
                for c in fetch(conn, f"PRAGMA table_info({quote_name('sqlite', name)})")[1]]
    else:
        _, rows = fetch(conn, COLUMNS[record["engine"]])
    tables = {}
    for schema, name, column, kind in rows:
        table = tables.setdefault((schema, name), {"schema": schema, "name": name, "columns": []})
        table["columns"].append({"name": column, "type": str(kind).lower()})
    return list(tables.values())


def quote_name(engine, name):
    if engine == "mysql":
        return "`" + name.replace("`", "``") + "`"
    if engine == "sqlserver":
        return "[" + name.replace("]", "]]") + "]"
    return '"' + name.replace('"', '""') + '"'


def json_value(value):
    """Convert a database value to something JSON can hold."""
    if value is None or isinstance(value, (bool, int, str)):
        return value[:MAX_CELL] if isinstance(value, str) else value
    if isinstance(value, float):
        return value if value - value == 0 else None  # NaN and infinity are not valid JSON
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            return None
        return int(value) if value == value.to_integral_value() and abs(value) < 2 ** 53 else float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (datetime.timedelta, uuid.UUID)):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        return f"<{len(data)} bytes>" if len(data) > 64 else base64.b64encode(data).decode()
    if isinstance(value, (list, tuple, set)):
        return [json_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): json_value(v) for k, v in value.items()}
    return str(value)[:MAX_CELL]


def read_rows(conn, record, table, limit):
    """Read the first rows of a table returned by list_tables."""
    engine, limit = record["engine"], int(limit)
    target = ".".join(quote_name(engine, part) for part in (table["schema"], table["name"]) if part)
    columns = ", ".join(quote_name(engine, c["name"]) for c in table["columns"])
    if engine == "sqlserver":
        sql = f"SELECT TOP ({limit}) {columns} FROM {target}"
    elif engine == "oracle":
        sql = f"SELECT {columns} FROM {target} FETCH FIRST {limit} ROWS ONLY"
    else:
        sql = f"SELECT {columns} FROM {target} LIMIT {limit}"
    names, rows = fetch(conn, sql)
    return names, [[json_value(v) for v in row] for row in rows]
