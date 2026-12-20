"""Jinja2 rendering for the dashboard pages.

The pages are still assembled in Python — routes build their cards from live
broker state and hand the result here — but the parts that are pure markup live
in `app/templates/` now instead of inside string constants. Markup in a .html
file gets syntax highlighting, a linter and a diff that reads like HTML; the
same markup inside a Python string gets none of those, which is how the shell
accumulated unclosed tags nobody could see.

Autoescaping is on. Every value a template interpolates is escaped unless it is
wrapped in `safe()` at the call site, so a template can only emit raw HTML where
the caller said out loud that it is HTML.
"""
from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from app import assets

TEMPLATE_DIR = Path(__file__).parent / "templates"

_env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(["html"]),
    # The markup is written to be read, but it is served to a phone on a mobile
    # connection: strip the indentation that makes it readable on the way out.
    trim_blocks=True,
    lstrip_blocks=True,
)

# Templates link their own assets, so a page's stylesheet and scripts are
# declared next to the markup that needs them rather than in a route far away.
_env.globals["stylesheet"] = lambda name: Markup(assets.stylesheet(name))
_env.globals["script"] = lambda name: Markup(assets.script(name))


def safe(html: str) -> Markup:
    """Mark a string as already-escaped HTML.

    Only for markup this application built. Anything derived from a broker
    response, a webhook payload or a form field goes into a template unwrapped,
    where autoescaping handles it.
    """
    return Markup(html)


def render(name: str, **context: object) -> str:
    return _env.get_template(name).render(**context)
