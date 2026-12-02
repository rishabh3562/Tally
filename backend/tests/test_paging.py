"""fetch_all must read past the 1000-row cap without overlapping or skipping."""

import httpx

from app.core.paging import fetch_all


class _Req:
    def __init__(self):
        self.params = httpx.QueryParams()


class _Builder:
    """Mimics postgrest-py: order()/range() rebuild the immutable params."""

    def __init__(self, rows):
        self.rows, self.request = rows, _Req()

    def order(self, col):
        self.request.params = self.request.params.set("order", col)
        return self

    def range(self, start, end):
        p = self.request.params.add("offset", start).add("limit", end - start + 1)
        self.request.params = p
        return self

    def execute(self):
        offs = self.request.params.get_list("offset")
        assert len(offs) == 1, "range params leaked from an earlier page"
        o, n = int(offs[0]), int(self.request.params["limit"])
        return type("R", (), {"data": self.rows[o:o + n]})()


def test_reads_every_page_exactly_once():
    rows = [{"id": i} for i in range(2345)]
    b = _Builder(rows)
    assert fetch_all(b, page=1000) == rows
    assert fetch_all(b, page=1000) == rows          # builder is reusable
    assert "offset" not in b.request.params         # and left as it was


def test_exact_multiple_of_page_size():
    rows = [{"id": i} for i in range(2000)]
    assert len(fetch_all(_Builder(rows), page=1000)) == 2000
