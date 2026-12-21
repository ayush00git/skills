"""Files sent in parts: the platform refuses requests over 1 MB.

Each request carries "upload" (a random id chosen by the browser), "part" (from 0), "parts" and "file"
(base64 of that part). Parts are sent in order; the last one returns the whole content.
"""
import base64
import re

PREFIX = "uploads/"
MAX_PARTS = 100


def receive(ctx, data):
    """Return (content, None) when the file is complete, or (None, reply) while parts are missing."""
    chunk = base64.b64decode(str(data.get("file") or ""), validate=True)
    if not data.get("upload"):
        return chunk, None
    upload = str(data["upload"])
    part, parts = int(data.get("part") or 0), int(data.get("parts") or 1)
    if not re.fullmatch(r"[A-Za-z0-9-]{16,64}", upload):
        raise ValueError("upload must be a random id of 16 to 64 letters and digits")
    if not 1 <= parts <= MAX_PARTS or not 0 <= part < parts:
        raise ValueError(f"part must be below parts, and parts at most {MAX_PARTS}")
    s3, bucket, key = ctx.S3_CLIENT, ctx.S3_DATA, f"{PREFIX}{upload}/"
    if part < parts - 1:
        s3.put_object(Bucket=bucket, Key=f"{key}{part}", Body=chunk)
        return None, {"ok": True, "received": part + 1, "parts": parts}
    try:
        content = b"".join(s3.get_object(Bucket=bucket, Key=f"{key}{i}")["Body"].read() for i in range(parts - 1))
    except Exception:
        raise ValueError("a part of the file is missing: send the file again")
    for i in range(parts - 1):
        s3.delete_object(Bucket=bucket, Key=f"{key}{i}")
    return content + chunk, None
