"""Generic typed blocks from main-content HTML."""

import pytest

from frankenweb.envelope import blocks as b
from frankenweb.envelope.types import ImageItem, Images, LinkItem, Links, Table

URL = "https://x.test/docs/page.html"


def test_links_resolved_once_each_in_order():
    html = (
        '<p><a href="#s">Section <b>two</b></a> <a href="../a.html">A</a>'
        '<a href="../a.html">A again</a> <a href="javascript:x()">js</a>'
        '<a href=" data:text/html,x">data</a><a>no href</a><a href="">empty</a>'
        "<a href='https://o.test/q?x=1&amp;y=2'>Other</a></p>"
    )
    assert b.generic_blocks(html, URL) == [
        Links(
            [
                LinkItem("Section two", f"{URL}#s"),
                LinkItem("A", "https://x.test/a.html"),
                LinkItem("Other", "https://o.test/q?x=1&y=2"),
            ]
        )
    ]


def test_images_resolved_deduplicated_and_no_data_uris():
    html = (
        '<img src="i.png" alt="pic"><img src="i.png" alt="again">'
        '<img src="data:image/png;base64,AA" alt="inline"><img alt="no src">'
        '<img src="/j.png">'
    )
    assert b.generic_blocks(html, URL) == [
        Images([ImageItem("https://x.test/docs/i.png", "pic"), ImageItem("https://x.test/j.png")])
    ]


def test_tables_with_header_caption_and_nested_tables():
    html = (
        "<table><caption>Sizes</caption><thead><tr><th>Size</th><th>Price</th></tr></thead>"
        "<tbody><tr><td>S</td><td>1<br>GBP</td></tr>"
        "<tr><td>M <table><tr><td>inner</td></tr></table></td><td>2</td></tr>"
        "<tr><td></td><td></td></tr></tbody></table>"
        "<table><tr><td>a</td><td>b</td></tr><tr><th>c</th><td>d</td></tr></table>"
        "<table></table>"
    )
    assert b.generic_blocks(html, URL) == [
        Table("Sizes", ["Size", "Price"], [["S", "1 GBP"], ["M inner", "2"]]),
        Table("", [], [["a", "b"], ["c", "d"]]),
    ]


def test_cells_without_rows_and_unclosed_markup():
    html = "<table><td>x</td><td>y<table><tr><td>z"
    assert b.generic_blocks(html, URL) == [Table("", [], [["x", "y z"]])]


def test_bounds(monkeypatch: pytest.MonkeyPatch):
    long = "w" * 1000
    html = "".join(f'<a href="/{i}">{long}</a>' for i in range(b.LINKS_MAX + 5))
    (links,) = b.generic_blocks(html, URL)
    assert isinstance(links, Links) and len(links.items) == b.LINKS_MAX
    assert len(links.items[0].text) == b.TEXT_MAX and links.items[0].text.endswith("…")
    imgs = "".join(f'<img src="/{i}.png">' for i in range(b.IMAGES_MAX + 5))
    (images,) = b.generic_blocks(imgs, URL)
    assert isinstance(images, Images) and len(images.items) == b.IMAGES_MAX
    row = "<tr>" + "<td>c</td>" * (b.COLS_MAX + 5) + "</tr>"
    table = "<table>" + row * (b.ROWS_MAX + 5) + "</table>"
    # Exercise each dimension separately from the aggregate byte budget.
    monkeypatch.setattr(b, "BLOCK_BYTES_MAX", 4_000_000)
    got = b.generic_blocks(table + "<table><td>x</table>" * (b.TABLES_MAX + 2), URL)
    assert len(got) == b.TABLES_MAX
    first = got[0]
    assert isinstance(first, Table)
    assert len(first.rows) == b.ROWS_MAX and len(first.rows[0]) == b.COLS_MAX


def test_nothing_gives_no_blocks():
    assert b.generic_blocks("<p>plain text</p>", URL) == []
    assert b.generic_blocks("", URL) == []


def test_budget_and_unclosed_anchors():
    for count in (4000, 8000):
        html = "".join(f'<a href="/{i}">x' for i in range(count)) + "</a>" * count
        (links,) = b.generic_blocks(html, URL)
        assert isinstance(links, Links) and len(links.items) == b.LINKS_MAX
        assert all(link.text == "x" for link in links.items)
    warnings = []
    html = "".join(f'<a href="{i}">x</a>' for i in range(500))
    (links,) = b.generic_blocks(html, URL + "a" * 3000 + "/", warnings)
    assert isinstance(links, Links)
    assert 1 < len(links.items) < 200
    assert warnings == ["generic blocks reached the byte limit"]
