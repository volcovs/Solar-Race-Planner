"""Built responses kept in memory until the data behind them changes.

Each entry is keyed by a name (e.g. "route") and stamped with a *version*: a cheap query result
that changes when the stored data does (latest plan id, newest forecast issue, ...). A request
runs only the version query; the JSON is built, serialised and gzipped once per version. A TTL
is a backstop for changes the version can't see (a segment's attributes edited in place).
"""

import gzip
import hashlib
import json
import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass

from fastapi import Request, Response

DEFAULT_TTL_S = 600.0
GZIP_MIN_BYTES = 1000
CLIENT_MAX_AGE_S = 30  # browsers may reuse a response this long, then revalidate with the ETag


@dataclass(frozen=True)
class CachedBody:
    version: Hashable
    built_at: float
    body: bytes
    gzipped: bytes | None
    etag: str


class ResponseCache:
    def __init__(self, ttl_s: float = DEFAULT_TTL_S):
        self.ttl_s = ttl_s
        self._entries: dict[str, CachedBody] = {}
        self._lock = threading.Lock()

    def get(self, key: str, version: Hashable, build: Callable[[], object]) -> CachedBody:
        """The cached body for `key` at `version`; built with `build()` (JSON-serialisable) if missing."""
        entry = self._entries.get(key)
        if self._fresh(entry, version):
            return entry
        with self._lock:  # one build per key at a time; others wait and reuse it
            entry = self._entries.get(key)
            if self._fresh(entry, version):
                return entry
            body = json.dumps(build(), separators=(",", ":"), allow_nan=False).encode()
            gzipped = gzip.compress(body, compresslevel=6) if len(body) >= GZIP_MIN_BYTES else None
            etag = '"' + hashlib.sha1(body, usedforsecurity=False).hexdigest() + '"'
            entry = CachedBody(version, time.monotonic(), body, gzipped, etag)
            self._entries[key] = entry
            return entry

    def _fresh(self, entry: CachedBody | None, version: Hashable) -> bool:
        if entry is None or entry.version != version:
            return False
        return time.monotonic() - entry.built_at < self.ttl_s

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def cached_response(request: Request, entry: CachedBody, media_type: str = "application/json") -> Response:
    """The entry as a response: 304 if the client has it, gzipped if the client accepts gzip."""
    headers = {
        "ETag": entry.etag,
        "Cache-Control": f"public, max-age={CLIENT_MAX_AGE_S}",
        "Vary": "Accept-Encoding",
    }
    if entry.etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    if entry.gzipped is not None and "gzip" in request.headers.get("accept-encoding", ""):
        return Response(entry.gzipped, media_type=media_type, headers={**headers, "Content-Encoding": "gzip"})
    return Response(entry.body, media_type=media_type, headers=headers)


# One cache per process; job_runner clears it when a new plan is stored.
responses = ResponseCache()
