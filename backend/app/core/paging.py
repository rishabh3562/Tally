"""Read every row of a PostgREST query, not just the first 1000.

Supabase caps a response at its "max rows" setting (1000 by default) and says
nothing when it truncates: a total computed over the first 1000 transactions is
silently wrong once a user has more. Every aggregate read goes through here.

postgrest-py's ``.range()`` APPENDS offset/limit to the request's (immutable)
query params, so a builder can't simply be re-ranged page after page. We
snapshot the params once and restore them before each page instead. A
zero-argument factory returning a fresh query is accepted too.
"""

from typing import Any

PAGE = 1000


def fetch_all(query: Any, *, page: int = PAGE, order: str | None = "id") -> list[dict]:
    """All rows of ``query`` (a select builder, or a function returning one).

    ``order`` is added as a tiebreaker (postgrest-py merges it with any ordering
    the query already has) so pages never overlap or skip rows."""
    build = query if callable(query) and not hasattr(query, "execute") else None
    base = build() if build else query
    if not hasattr(base, "request"):
        # Not a real PostgREST builder (e.g. a test double): it has no cap.
        return base.execute().data or []
    original = base.request.params
    try:
        if order:
            base = base.order(order)
        params = base.request.params
        rows: list[dict] = []
        start = 0
        while True:
            base.request.params = params
            chunk = base.range(start, start + page - 1).execute().data or []
            rows.extend(chunk)
            if len(chunk) < page:
                return rows
            start += page
    finally:
        base.request.params = original   # leave the caller's builder as it was
