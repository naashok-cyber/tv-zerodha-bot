"""Static asset URLs for the dashboard shell.

The CSS and the page scripts used to be Python string constants concatenated
into every response — roughly 24 KB of stylesheet re-sent on each page view,
uncacheable because it lived inside the HTML. They are files under
`app/static/` now, linked by URL.

Every URL carries `?v=<content hash>`, which is what makes it safe to serve
them with a one-year `max-age`: the file's bytes decide its URL, so a deploy
that changes a stylesheet changes its link, and a deploy that does not leaves
the browser's copy alone. Hashes are computed once per process because the
files ship inside the image and cannot change while it runs.
"""
from __future__ import annotations

import hashlib
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from starlette.staticfiles import StaticFiles

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# One year, immutable: the hash in the query string is the cache key, so a
# stale copy can only be served for a URL whose bytes really are unchanged.
CACHE_CONTROL = "public, max-age=31536000, immutable"


@lru_cache(maxsize=None)
def url(name: str) -> str:
    """`/static/<name>?v=<hash>` for a file under `app/static/`.

    A missing file returns the unhashed URL rather than raising: a broken
    stylesheet link renders an ugly page, an exception here renders none at
    all, and the mount below will answer that request with a 404 either way.
    """
    path = STATIC_DIR / name
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
    except OSError as exc:
        log.error("static asset %s is unreadable: %s", path, exc)
        return f"/static/{name}"
    return f"/static/{name}?v={digest}"


def stylesheet(name: str) -> str:
    return f"<link rel='stylesheet' href='{url(name)}'>"


def script(name: str) -> str:
    """A blocking classic script, deliberately.

    `defer` would move execution to after the parse, which reads like an
    improvement until you remember that /control's scripts are placed where
    they are on purpose — `swipe.js` runs mid-document and expects the tab bar
    above it to exist and the panels below it not to matter yet. A plain
    `<script src>` executes exactly where an inline block used to, so moving a
    file out of Python changes nothing about when it runs.
    """
    return f"<script src='{url(name)}'></script>"


def fingerprint(*names: str) -> str:
    """A short hash over several assets, for the service worker's cache name.

    The worker precaches asset URLs, so its own body has to change whenever one
    of them does — otherwise browsers see an identical worker, skip the
    install, and keep serving last deploy's stylesheet from the old cache.
    """
    joined = "".join(url(n) for n in names).encode()
    return hashlib.sha256(joined).hexdigest()[:8]


class HashedStatic(StaticFiles):
    """Serves `app/static/` and caches hard, but only for hashed URLs.

    A request that carries no `?v=` is either hand-typed or left over from a
    build that predates the hashing, and pinning that for a year would make the
    stale copy unfixable without a URL change. Those get the ordinary
    revalidate-every-time treatment instead.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Any:
        response = super().file_response(*args, **kwargs)
        scope = kwargs.get("scope") or next(
            (a for a in args if isinstance(a, dict) and "query_string" in a), None
        )
        query = (scope or {}).get("query_string", b"")
        response.headers["Cache-Control"] = (
            CACHE_CONTROL if b"v=" in query else "no-cache"
        )
        return response
