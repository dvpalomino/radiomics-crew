"""HTTP for bibliographic APIs: retries, polite pacing, and no secrets in error messages."""

from __future__ import annotations

import re
import threading
import time

import requests

from .. import __version__

_last: dict[str, float] = {}
_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()

# Seconds between calls to one host. arXiv asks for three.
_INTERVAL = {"export.arxiv.org": 3.0, "api.semanticscholar.org": 1.1, "eutils.ncbi.nlm.nih.gov": 0.35}


class SourceError(RuntimeError):
    """A database could not be queried. The review records it rather than continuing as if it had."""


def redact(text: str) -> str:
    return re.sub(r"((?:api_key|email|mailto|key|token)=)[^&\s'\"]+", r"\1***", str(text), flags=re.I)


def get(url: str, params: dict | None = None, headers: dict | None = None, timeout: int = 60, tries: int = 5):
    host = url.split("/")[2]
    with _guard:
        lock = _locks.setdefault(host, threading.Lock())
    error = ""
    for attempt in range(tries):
        with lock:
            wait = _INTERVAL.get(host, 0.15) - (time.monotonic() - _last.get(host, -1e9))
            if wait > 0:
                time.sleep(wait)
            _last[host] = time.monotonic()
        try:
            r = requests.get(
                url,
                params=params,
                timeout=timeout,
                headers={"User-Agent": f"radiomics-crew/{__version__}", **(headers or {})},
            )
        except requests.RequestException as exc:
            error = redact(f"{type(exc).__name__}: {exc}")
        else:
            if r.ok:
                return r
            error = f"HTTP {r.status_code} from {host}: {redact(r.text[:200])}"
            if r.status_code not in {408, 425, 429, 500, 502, 503, 504}:
                raise SourceError(error)
            retry_after = r.headers.get("Retry-After", "")
            if retry_after.isdigit():
                time.sleep(min(int(retry_after), 60))
                continue
        if attempt < tries - 1:
            time.sleep(min(2 ** (attempt + 1), 30))
    raise SourceError(f"{host} failed after {tries} attempts. {error}")
