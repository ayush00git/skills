"""Local copy of imported tables: rows in PostgreSQL (JSONB), searchable text in Milvus (BM25)."""
import json

COLLECTION = "truchat_db"
TOP_VALUES = 8

TABLES = """
CREATE TABLE IF NOT EXISTS truchat_db_tables (
  account text, source_schema text, source_table text, columns jsonb NOT NULL, row_count int NOT NULL,
  truncated boolean NOT NULL, imported_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (account, source_schema, source_table));
CREATE TABLE IF NOT EXISTS truchat_db_rows (
  account text, source_schema text, source_table text, row_no int, data jsonb NOT NULL,
  PRIMARY KEY (account, source_schema, source_table, row_no));"""


def ensure_storage(pg, m):
    """Create the PostgreSQL tables and the Milvus collection when they are missing."""
    with pg.cursor() as cur:
        cur.execute(TABLES)
    pg.commit()
    if m.has_collection(COLLECTION):
        return False
    from pymilvus import DataType, Function, FunctionType
    schema = m.create_schema(auto_id=True)
    schema.add_field("id", DataType.INT64, is_primary=True)
    for name, size in (("account", 64), ("source_schema", 512), ("source_table", 512), ("kind", 16)):
        schema.add_field(name, DataType.VARCHAR, max_length=size)
    schema.add_field("row_no", DataType.INT64)
    schema.add_field("text", DataType.VARCHAR, max_length=8192, enable_analyzer=True)
    schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(Function(name="text_bm25", function_type=FunctionType.BM25,
                                 input_field_names=["text"], output_field_names=["sparse"]))
    idx = m.prepare_index_params()
    idx.add_index(field_name="sparse", index_type="SPARSE_INVERTED_INDEX", metric_type="BM25")
    m.create_collection(COLLECTION, schema=schema, index_params=idx)
    return True


def clip(text, size=8000):
    """Milvus counts VARCHAR length in bytes."""
    return text.encode("utf-8", "replace")[:size].decode("utf-8", "ignore")


def where(account, schema=None, table=None):
    parts = [("account", account)] + ([("source_schema", schema), ("source_table", table)] if table is not None else [])
    return " and ".join(f"{k} == {json.dumps(v, ensure_ascii=False)}" for k, v in parts)


def summary(label, names, rows, truncated):
    """Describe the whole table, so questions about totals do not depend on single rows."""
    scope = f"only the first {len(rows)} rows were imported, totals cover those rows" if truncated else f"{len(rows)} rows in total"
    lines = [f"Summary of table {label}: {scope}."]
    for i, name in enumerate(names):
        values = [r[i] for r in rows if r[i] is not None]
        numbers = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if values and len(numbers) == len(values):
            total = sum(numbers)
            lines.append(f"{name}: number, {len(values)} values, min {min(numbers)}, max {max(numbers)}, "
                         f"sum {round(total, 4)}, average {round(total / len(numbers), 4)}")
            continue
        counts = {}
        for v in values:
            v = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            counts[v] = counts.get(v, 0) + 1
        top = sorted(counts.items(), key=lambda c: -c[1])[:TOP_VALUES]
        common = "; most common: " + ", ".join(f"{k[:60]} ({n})" for k, n in top) if top and top[0][1] > 1 else ""
        lines.append(f"{name}: {len(values)} values, {len(counts)} different{common}")
    return clip("\n".join(lines))


def replace_table(pg, m, account, table, names, rows, truncated):
    """Replace the local copy of one table. PostgreSQL commits only after Milvus has accepted the rows."""
    schema, name = table["schema"], table["name"]
    label = f"{schema}.{name}" if schema else name
    base = {"account": account, "source_schema": schema, "source_table": name}
    docs = [{**base, "kind": "summary", "row_no": -1, "text": summary(label, names, rows, truncated)}]
    docs += [{**base, "kind": "row", "row_no": i, "text": clip(f"Table {label}, row {i + 1}. " + "; ".join(
        f"{n}: {v}" for n, v in zip(names, row) if v is not None))} for i, row in enumerate(rows)]
    m.load_collection(COLLECTION)
    old = [r["id"] for r in m.query(COLLECTION, filter=where(account, schema, name), output_fields=["id"],
                                    limit=16384, consistency_level="Strong")]
    added = []
    try:
        with pg.cursor() as cur:
            remove(cur, account, schema, name)
            cur.execute("INSERT INTO truchat_db_tables (account, source_schema, source_table, columns, row_count, truncated) "
                        "VALUES (%s, %s, %s, %s, %s, %s)", (account, schema, name, json.dumps(table["columns"]), len(rows), truncated))
            cur.executemany("INSERT INTO truchat_db_rows VALUES (%s, %s, %s, %s, %s)", [
                (account, schema, name, i, json.dumps(dict(zip(names, row)), ensure_ascii=False).replace("\\u0000", ""))
                for i, row in enumerate(rows)])
        # insert first and delete the old entries last, so a failure leaves the old copy searchable
        for i in range(0, len(docs), 500):
            added += m.insert(COLLECTION, docs[i:i + 500])["ids"]
        pg.commit()
    except Exception:
        pg.rollback()
        if added:
            m.delete(COLLECTION, ids=list(added))
        raise
    if old:
        m.delete(COLLECTION, ids=old)


def remove(cur, account, schema=None, table=None):
    for target in ("truchat_db_rows", "truchat_db_tables"):
        if table is None:
            cur.execute(f"DELETE FROM {target} WHERE account = %s", (account,))
        else:
            cur.execute(f"DELETE FROM {target} WHERE account = %s AND source_schema = %s AND source_table = %s", (account, schema, table))


def delete(pg, m, account, schema=None, table=None):
    m.delete(COLLECTION, filter=where(account, schema, table))
    with pg.cursor() as cur:
        remove(cur, account, schema, table)
    pg.commit()


def imported_tables(pg, account):
    with pg.cursor() as cur:
        cur.execute("SELECT source_schema, source_table, columns, row_count, truncated, imported_at FROM truchat_db_tables "
                    "WHERE account = %s ORDER BY 1, 2", (account,))
        return [{"schema": s, "name": t, "columns": c, "rows": n, "truncated": x, "imported_at": at.isoformat()}
                for s, t, c, n, x, at in cur.fetchall()]


def rows_page(pg, account, schema, table, offset, limit):
    with pg.cursor() as cur:
        cur.execute("SELECT data FROM truchat_db_rows WHERE account = %s AND source_schema = %s AND source_table = %s "
                    "ORDER BY row_no OFFSET %s LIMIT %s", (account, schema, table, offset, limit))
        return [r[0] for r in cur.fetchall()]


def search(m, account, query, limit):
    m.load_collection(COLLECTION)
    hits = m.search(COLLECTION, data=[query], anns_field="sparse", limit=limit, filter=where(account), consistency_level="Strong",
                    output_fields=["source_schema", "source_table", "kind", "row_no", "text"], search_params={"metric_type": "BM25"})
    return [{"schema": h["entity"]["source_schema"], "table": h["entity"]["source_table"], "kind": h["entity"]["kind"],
             "row": h["entity"]["row_no"], "text": h["entity"]["text"], "score": round(h["distance"], 3)} for h in hits[0]]
