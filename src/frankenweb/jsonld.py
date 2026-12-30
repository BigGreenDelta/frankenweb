"""Shared schema.org records for page metadata and ratings."""

import json
from collections.abc import Iterator
from typing import Any

from lxml.html import HtmlElement


def schema_type(node: dict[str, Any]) -> set[str]:
    raw = node.get("@type", [])
    values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return {name.rsplit("/", 1)[-1] for name in values if isinstance(name, str)}


def nodes(tree: HtmlElement, limit: int) -> Iterator[dict[str, Any]]:
    """Read top-level records and graphs without descending into list entries."""
    for script in tree.xpath("//script[@type='application/ld+json']")[:limit]:
        try:
            doc = json.loads(script.text or "")
        except ValueError, RecursionError:
            continue
        records = doc if isinstance(doc, list) else [doc]
        for record in records[:limit]:
            if not isinstance(record, dict):
                continue
            graph = record.get("@graph")
            nodes = graph if isinstance(graph, list) else [record]
            for node in nodes[:limit]:
                if isinstance(node, dict):
                    yield node
