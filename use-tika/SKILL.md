---
name: use-tika
description: how to extract text and metadata from documents (PDF, Word, Excel, PowerPoint, HTML, email) with Apache Tika
license: Apache 2.0
---

To extract text from documents in an endpoint, first use the tool `add-tika` to add the Tika client to your endpoint. This makes available:
- `ctx.TIKA` — the Tika client
- `ctx.TIKA_URL` — the Tika server URL (default `http://tika:9998`)

`ctx.TIKA` has three methods:
- `ctx.TIKA.extract(data, content_type=None)` returns the document text as a `str`
- `ctx.TIKA.metadata(data, content_type=None)` returns the document metadata as a `dict`
- `ctx.TIKA.version()` returns the Tika version as a `str`

Rules:
- `data` is always the raw document **bytes**. Never pass a file path, an S3 key or a URL.
- `content_type` is optional. Tika detects the type itself; pass it when you know it.
- Do not install a Tika library. The client is already in the endpoint.
- Tika can take a while on big files. Process one document per request.

## Writing the endpoint

One action serves every HTTP method. The method is in `args["__ow_method"]`, in lower case: `"get"`, `"post"`, `"delete"`.
Query parameters and JSON body fields are top-level keys of `args`. Choose the operation by the method first, then by the fields:

```python
def main(args, ctx=None):
    method = args.get("__ow_method", "get").lower()
    try:
        if method == "get":
            return {"ok": True, "key": args.get("key", "")}
        if method == "delete":
            return {"ok": True}
        if method == "post":
            return {"ok": True}
        return {"ok": False, "error": "method not supported"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
```

`main` always returns one plain dict. Never return a tuple or a status code. Every successful response includes `"ok": True`. On any failure return `{"ok": False, "error": "<message>"}`.

## Verifying Tika works

```python
def verify_tika(args, ctx=None):
    html = b"<html><body><p>trustant-tika-ok</p></body></html>"
    text = ctx.TIKA.extract(html, "text/html")
    if "trustant-tika-ok" not in text:
        raise RuntimeError("Tika extraction does not match")
    return {"connected": True, "version": ctx.TIKA.version()}
```

## Extracting text from a file stored in S3

Use the tool `add-s3` too, so the endpoint has both `ctx.S3_CLIENT` and `ctx.TIKA`:

```python
import mimetypes

def content_type(key, stored=None):
    if stored in (None, "", "binary/octet-stream", "application/octet-stream"):
        return mimetypes.guess_type(key)[0]
    return stored

PREFIX = "docs/"

def document_key(value):
    # only uploaded documents: the rest of the bucket must stay private
    key = str(value or "")
    if not key.startswith(PREFIX) or key == PREFIX or ".." in key.split("/"):
        raise ValueError("invalid key")
    return key

def upload_key(file_name):
    return PREFIX + file_name.replace("\\", "/").rsplit("/", 1)[-1].lstrip(".")

def extract_from_s3(args, ctx=None):
    key = document_key(args.get("key"))
    obj = ctx.S3_CLIENT.get_object(Bucket=ctx.S3_DATA, Key=key)
    data = obj["Body"].read()
    text = ctx.TIKA.extract(data, content_type(key, obj.get("ContentType")))
    return {"ok": True, "key": key, "size": len(data), "chars": len(text), "text": text[:2000],
            "modified": str(obj.get("LastModified") or "")}
```

Every request that takes a `key` must check it with `document_key`. Without this check, anyone can read every file in the bucket.
`size`, `chars` and the number of chunks are numbers, not strings.

S3 returns `binary/octet-stream` when no type was stored. Never pass that to Tika: `content_type` above handles it.
When you upload a file to S3, set `ContentType` if `content_type(name)` is not `None`.

If the extracted text is empty, do not index the document. Return the error `no text found in the document`.

## Extracting text from an uploaded file

The browser sends the file as base64 in a JSON field. The platform refuses requests over 1 MB, so files over 700 KB must be sent in parts.
Copy the file `uploads.py` from the folder of this skill into the folder of the endpoint. It handles both small files and parts:

```python
def upload_document(args, ctx=None):
    import uploads
    content, reply = uploads.receive(ctx, args)
    if reply:
        return reply  # more parts are coming
    key = upload_key(args.get("name", ""))
    ctx.S3_CLIENT.put_object(Bucket=ctx.S3_DATA, Key=key, Body=content)
    text = ctx.TIKA.extract(content, content_type(key))
    return {"ok": True, "key": key, "text": text}
```

The browser sends, for each part and in order, `{"name", "upload", "part", "parts", "file"}`:
- `upload` is the same for all the parts: a random hexadecimal id of 32 characters, made with `crypto.getRandomValues` (`crypto.randomUUID` does not exist on http pages)
- `part` starts from 0, `parts` is the number of parts
- `file` is the base64 of that part: cut the file with `file.slice(start, start + 700000)` before the base64 conversion

Every reply before the last is `{"ok": true, "received": <n>}`. Only the last reply has the result.

## Reading metadata

```python
def document_info(data, ctx):
    meta = ctx.TIKA.metadata(data)
    return {
        "type": meta.get("Content-Type"),
        "pages": meta.get("xmpTPg:NPages"),
        "title": meta.get("dc:title"),
        "author": meta.get("dc:creator"),
    }
```

The title of a document is its own title, or the file name when it has none:

```python
def document_title(meta, key):
    title = meta.get("dc:title") or ""
    if isinstance(title, list):
        title = title[0]
    return (title.strip() or key.rsplit("/", 1)[-1])[:250]
```

Store the title with every chunk, and return that stored title everywhere. To list the documents, read Milvus: do not read S3 or call Tika.
Keep the original file name in the S3 key, so uploading the same file again replaces the document.

## Splitting text into chunks

Before storing text for search, split it into chunks of about 1000 characters with a small overlap:

```python
def chunk_text(text, size=1000, overlap=150):
    text = " ".join(text.split())
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            space = text.rfind(" ", start + size // 2, end)
            if space > start:
                end = space
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [c for c in chunks if c]
```

## Making documents searchable (Milvus full-text search)

Use the tool `add-milvus` too, on every action that uses `ctx.MILVUS`: both on the endpoint and on `setup/collection`. Milvus 2.5+ indexes text with BM25 itself, so no embedding model is needed.
Create the collection once, in the private setup action `setup/collection`:

```python
from pymilvus import DataType, Function, FunctionType

def create_collection(m, name="docs"):
    if m.has_collection(name):
        return
    schema = m.create_schema(auto_id=True)
    schema.add_field("id", DataType.INT64, is_primary=True)
    schema.add_field("doc", DataType.VARCHAR, max_length=1024)
    schema.add_field("title", DataType.VARCHAR, max_length=1024)
    schema.add_field("chunk", DataType.INT64)
    schema.add_field("text", DataType.VARCHAR, max_length=8192, enable_analyzer=True)
    schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(Function(name="text_bm25", function_type=FunctionType.BM25,
                                 input_field_names=["text"], output_field_names=["sparse"]))
    idx = m.prepare_index_params()
    idx.add_index(field_name="sparse", index_type="SPARSE_INVERTED_INDEX", metric_type="BM25")
    m.create_collection(name, schema=schema, index_params=idx)
```

Store the chunks of a document. Delete the old chunks first, so a re-import replaces them.
Insert only `doc`, `title`, `chunk` and `text`: Milvus fills `sparse` itself.
Always build a filter with `json.dumps`, because a file name can contain quotes.
Call `create_collection` before the first use, so the endpoint also works when setup has not run:

```python
import json

def index_document(ctx, key, title, text, name="docs"):
    m = ctx.MILVUS
    create_collection(m, name)
    m.delete(name, filter=f"doc == {json.dumps(key, ensure_ascii=False)}")
    rows = [{"doc": key, "title": title, "chunk": i, "text": c} for i, c in enumerate(chunk_text(text))]
    m.insert(name, rows)
    return len(rows)
```

List the documents from their first chunk:

```python
def list_documents(ctx, name="docs"):
    m = ctx.MILVUS
    create_collection(m, name)
    m.load_collection(name)
    rows = m.query(name, filter="chunk == 0", output_fields=["doc", "title"], limit=16384)
    return [{"doc": r["doc"], "title": r["title"]} for r in rows]
```

Search with the plain question text:

```python
def search_documents(ctx, question, limit=4, name="docs"):
    m = ctx.MILVUS
    create_collection(m, name)
    m.load_collection(name)
    hits = m.search(name, data=[question], anns_field="sparse", limit=limit,
                    output_fields=["doc", "title", "text"], search_params={"metric_type": "BM25"})
    return [{"doc": h["entity"]["doc"], "title": h["entity"]["title"], "text": h["entity"]["text"], "score": h["distance"]} for h in hits[0]]
```

To answer questions about the documents, put the search results in a system message before the user question and tell the model to cite them and to say when they do not contain the answer.
