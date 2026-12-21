"""Rendering an Envelope for the caller (plan 8.3): Envelope in, text blocks out.

Rendering happens after the cache and never refetches. The cache (S2.3) stores the
Envelope and calls render() for every answer, with the versioned Hit.ref, so another
format, other fields or sections, or the next page all come from the stored
result. render() never changes the Envelope it is given.

Request options (parse_options), all checked strictly:

- format, required: "markdown", "json", or ["markdown", "json"]. Both give two text
  blocks, the Markdown first.
- max_chars: 1 to 20,000,000 characters of Markdown content after front matter.
  For JSON it limits the markdown field and oversize extracted evidence is
  omitted with a warning. Pages prefer a block boundary (sections.cut).
- cursor: a next_cursor from an earlier answer: the next page of the same result.
- fields: which parts come back: "meta", "body", "blocks", or "blocks.<type>".
  Default: all. "url" and "schema_version" always come back, and the paging keys
  (chars, chars_total, truncated, next_cursor) come with either meta or body.
- sections: keep only the Markdown sections whose heading matches (sections.select).

JSON includes blocks on the first page or when fields names them. Markdown
paginates the body and blocks together.

The Markdown format leaves out blocks that repeat the body: the links block, and a
table block whose cells are all in the body, show only when fields names them
(_shown). The JSON format always carries them.

The Markdown format is YAML front matter, the body, then the blocks as Markdown
tables. Front matter values are JSON, which YAML reads as it is.
"""

import dataclasses
import json
import math
import types
import typing
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from ..stats import tokens_est
from . import cursor as cursor_mod
from . import sections as sections_mod
from .types import (
    BLOCK_TYPES,
    ENVELOPE_SCHEMA_VERSION,
    OPTIONAL_OFFER_FIELDS,
    Cost,
    Cursor,
    Envelope,
    ExtractedField,
    Images,
    Links,
    Price,
    ProductFacts,
    Table,
    Variants,
    price_label,
)

type Format = Literal["markdown", "json"]
FORMATS: tuple[Format, ...] = ("markdown", "json")
GROUPS = ("meta", "body", "blocks")
FIELD_CHOICES = GROUPS + tuple(f"blocks.{t}" for t in BLOCK_TYPES)
ALWAYS = ("url", "schema_version")
PAGING = ("chars", "chars_total", "truncated", "next_cursor")
BODY = ("markdown", *PAGING)
FRONT_MATTER = (
    "url",
    "final_url",
    "title",
    "status",
    "engine",
    "fetched_at",
    "from_cache",
    "chars",
    "chars_total",
    "truncated",
    "next_cursor",
    "tokens_est",
    "cost",
    "warnings",
)
OPTION_KEYS = ("format", "max_chars", "cursor", "fields", "sections", "max_response_bytes")
LIST_MAX = 32  # entries in fields or sections
NAME_MAX = 200
PAGE_MAX = 20_000_000
WARNING_MAX = 1024


class InputError(ValueError):
    """A request option is missing or wrong: the caller's mistake (a bad_request row)."""


@dataclass(frozen=True)
class RenderOpts:
    formats: tuple[Format, ...]
    max_chars: int | None = None
    cursor: str | None = None
    fields: tuple[str, ...] | None = None  # None: everything
    sections: tuple[str, ...] | None = None
    cursor_variant: str = ""
    max_response_bytes: int | None = None


@dataclass(frozen=True)
class Rendered:
    texts: list[str]  # one text block per format, Markdown first
    formats: tuple[Format, ...]
    chars: int  # Markdown content characters, or JSON body characters
    chars_total: int  # content characters before sections and max_chars
    truncated: bool
    next_cursor: str | None
    tokens_est: int  # of the texts as returned
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- options


def parse_format(value: Any) -> tuple[Format, ...]:
    """Required: "markdown", "json", or both as a list. No default. Both: Markdown first."""
    choices = 'format is required: "markdown", "json", or ["markdown", "json"]'
    if value == "markdown":
        return ("markdown",)
    if value == "json":
        return ("json",)
    if value in (["markdown", "json"], ["json", "markdown"]):
        return FORMATS
    raise InputError(choices)


def _str_list(value: Any, name: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or len(value) > LIST_MAX
        or not all(isinstance(v, str) and v for v in value)
    ):
        raise InputError(f"{name} must be a list of 1 to {LIST_MAX} non-empty strings")
    for item in value:
        if len(item) > NAME_MAX:
            raise InputError(f"a {name} entry is at most {NAME_MAX} characters")
        if not item.strip():
            raise InputError(f"{name} must be non-empty")
        try:
            item.encode()
        except UnicodeEncodeError:
            raise InputError(f"{name} must contain valid Unicode") from None
    return tuple(dict.fromkeys(value))


def parse_options(body: Mapping[str, Any]) -> RenderOpts:
    """The rendering options of one request. Keys other than OPTION_KEYS are not
    looked at (the caller checks the rest of its request)."""
    formats = parse_format(body.get("format"))
    max_chars = body.get("max_chars")
    if max_chars is not None and (
        not isinstance(max_chars, int)
        or isinstance(max_chars, bool)
        or not 1 <= max_chars <= PAGE_MAX
    ):
        raise InputError(f"max_chars must be an integer from 1 to {PAGE_MAX}")
    cursor = body.get("cursor")
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor:
            raise InputError("cursor must be the next_cursor string of an earlier answer")
        try:
            cursor_mod.decode(cursor)
        except cursor_mod.BadCursor as exc:
            raise InputError(str(exc)) from None
    fields = body.get("fields")
    if fields is not None:
        fields = _str_list(fields, "fields")
        unknown = [f for f in fields if f not in FIELD_CHOICES]
        if unknown:
            raise InputError(f"unknown fields {unknown[0]!r}; choices: {', '.join(FIELD_CHOICES)}")
    sections = body.get("sections")
    if sections is not None:
        sections = _str_list(sections, "sections")
    limit = body.get("max_response_bytes")
    if limit is not None and (type(limit) is not int or not 1024 <= limit <= PAGE_MAX):
        raise InputError("max_response_bytes must be an integer from 1024 to 20000000")
    return RenderOpts(formats, max_chars, cursor, fields, sections, max_response_bytes=limit)


# ---------------------------------------------------------------- JSON shape


def to_json(env: Envelope) -> dict[str, Any]:
    """The JSON envelope of plan 8.2: asdict, with Cost.cost_class as "class"."""
    out = asdict(env)
    for name in ("extraction", "available_on_request", "payload", "download"):
        if out[name] is None:
            del out[name]
    if evidence := out.get("extraction"):
        for item in evidence["fields"].values():
            if not item["alternatives"]:
                del item["alternatives"]
    for block in out["blocks"]:
        items = block["rows"] if block["type"] == "variants" else [block]
        for item in items:
            for key in ("price", "other_price", "was"):
                if isinstance(price := item.get(key), dict):
                    for field_name in OPTIONAL_OFFER_FIELDS[Price]:
                        if price[field_name] is None:
                            del price[field_name]
        if block["type"] == "product_facts":
            for field_name in OPTIONAL_OFFER_FIELDS[ProductFacts]:
                if block[field_name] is None:
                    del block[field_name]
    cost = out["cost"]
    out["cost"] = {"class": cost.pop("cost_class"), **cost}
    return out


def _value(tp: Any, raw: Any, where: str, complete: bool) -> Any:
    """raw (parsed JSON) as the type tp of a types.py field. Strict: a wrong shape
    is a ValueError naming where."""
    if isinstance(tp, typing.TypeAliasType):
        return _value(tp.__value__, raw, where, complete)
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin in (types.UnionType, typing.Union):
        if raw is None and type(None) in args:
            return None
        members = [a for a in args if a is not type(None)]
        if len(members) == 1:
            return _value(members[0], raw, where, complete)
        for member in members:
            if member is type(raw) or (type(raw) is list and typing.get_origin(member) is list):
                return _value(member, raw, where, complete)
        kinds = {_literal_type(m): m for m in members}
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("type"), str)
            or raw["type"] not in kinds
        ):
            raise ValueError(f"{where}: not one of {sorted(k for k in kinds if k)}")
        return _value(kinds[raw["type"]], raw, where, complete)
    if origin is list:
        if not isinstance(raw, list):
            raise ValueError(f"{where}: a list expected")
        return [_value(args[0], v, f"{where}[{i}]", complete) for i, v in enumerate(raw)]
    if origin is dict:
        if not isinstance(raw, dict):
            raise ValueError(f"{where}: an object expected")
        return {
            _value(args[0], k, where, complete): _value(args[1], v, f"{where}.{k}", complete)
            for k, v in raw.items()
        }
    if origin is Literal:
        if raw not in args:
            raise ValueError(f"{where}: {raw!r} is not one of {list(args)}")
        return raw
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        return _object(tp, raw, where, complete)
    if tp is float and isinstance(raw, int | float) and not isinstance(raw, bool):
        if isinstance(raw, float) and not math.isfinite(raw):
            raise ValueError(f"{where}: finite number expected")
        return raw
    if tp in (str, int, bool) and type(raw) is tp:
        if isinstance(raw, str):
            raw.encode()
        return raw
    raise ValueError(f"{where}: {type(raw).__name__} is not {getattr(tp, '__name__', tp)}")


def _literal_type(cls: Any) -> str:
    hint = typing.get_type_hints(cls).get("type")
    return typing.get_args(hint)[0] if typing.get_origin(hint) is Literal else ""


def _object(cls: type, raw: Any, where: str, complete: bool) -> Any:
    if not isinstance(raw, dict) or not all(isinstance(k, str) for k in raw):
        raise ValueError(f"{where}: an object expected")
    hints = typing.get_type_hints(cls)
    names = {f.name: f for f in dataclasses.fields(typing.cast(Any, cls))}
    json_names = {("class" if (cls, n) == (Cost, "cost_class") else n): n for n in names}
    unknown = sorted(set(raw) - set(json_names))
    if unknown:
        raise ValueError(f"{where}: unknown keys {unknown}")
    # Validate before construction. Defaults would hide missing data such
    # as the price source or a variant's identifier on a cached page.
    additive = {
        Envelope: {"extraction", "available_on_request", "payload", "download"},
        ExtractedField: {"alternatives"},
    }.get(cls, set()) | set(OPTIONAL_OFFER_FIELDS.get(cls, ()))
    if complete and (missing := json_names.keys() - raw.keys() - additive):
        raise ValueError(f"{where}: missing keys {sorted(missing)}")
    kw = {
        json_names[k]: _value(hints[json_names[k]], v, f"{where}.{k}", complete)
        for k, v in raw.items()
    }
    try:
        return cls(**kw)
    except TypeError as exc:  # a required field is missing
        raise ValueError(f"{where}: {exc}") from None


def from_json(doc: dict[str, Any], *, complete: bool = False) -> Envelope:
    """The Envelope of a full JSON envelope (to_json output): the cache's way back.
    from_json(to_json(env)) == env. With complete=True every object must contain all its
    fields. Otherwise omitted fields take defaults. Unknown keys and wrong types fail."""
    if (
        not isinstance(doc, dict)
        or doc.get("schema_version", ENVELOPE_SCHEMA_VERSION) != ENVELOPE_SCHEMA_VERSION
    ):
        raise ValueError("unsupported envelope schema_version")
    return _object(Envelope, doc, "envelope", complete)


def restore_cursor(doc: dict[str, Any]) -> Envelope:
    """Decode a cursor hit. A corrupt entry expires without falling back to a fetch."""
    try:
        return from_json(doc, complete=True)
    except ValueError:
        raise cursor_mod.CursorExpired("invalid cached envelope") from None


def _keys(fields: tuple[str, ...] | None) -> tuple[set[str], set[str] | None]:
    """(top-level keys to keep, block types to keep; None for all)."""
    every = {f for f in Envelope.__dataclass_fields__}
    if fields is None:
        return every, None
    keep = set(ALWAYS)
    if "meta" in fields:
        keep |= every - {"markdown", "blocks"}
    if "body" in fields:
        keep |= set(BODY)
    kinds: set[str] | None = None
    if "blocks" not in fields:
        kinds = {f.split(".", 1)[1] for f in fields if f.startswith("blocks.")}
    if kinds is None or kinds:
        keep.add("blocks")
    return keep, kinds


# ---------------------------------------------------------------- Markdown shape


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        if (
            {"amount", "currency"}
            <= value.keys()
            <= {
                "amount",
                "currency",
                *OPTIONAL_OFFER_FIELDS[Price],
            }
        ):
            value = price_label(
                f"{value['amount']} {value['currency']}",
                value.get("offer_type"),
                value.get("condition"),
                value.get("condition_note"),
                value.get("seller"),
            )
        else:
            value = ", ".join(f"{k}: {v}" for k, v in value.items())
    elif isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    text = " ".join(str(value).split())
    return text.replace("\\", "\\\\").replace("|", "\\|")


def _table(columns: list[str], rows: list[list[Any]]) -> str:
    lines = [
        "| " + " | ".join(_cell(c) for c in columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    lines += ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return "\n".join(lines)


def block_markdown(block: dict[str, Any]) -> str:
    """One block as a heading and a Markdown table."""
    kind = block["type"]
    if kind == "product_facts":
        skipped = {"type", "attributes", "specifications"}
        rows = [[k, v] for k, v in block.items() if k not in skipped and v not in (None, "")]
        rows.extend([k, v] for k, v in (block.get("attributes") or {}).items())
        parts = ["### Product facts", _table(["field", "value"], rows)]
        for group, specs in (block.get("specifications") or {}).items():
            parts.extend(
                (
                    f"#### {_cell(group)}",
                    _table(["field", "value"], [[k, v] for k, v in specs.items()]),
                )
            )
        return "\n\n".join(parts)
    if kind == "variants":
        dims = list(block["dimensions"])
        ids = [k for k in ("asin", "sku") if any(r[k] for r in block["rows"])]
        cols = [*dims, *ids, "price", "was", "availability"]
        rows = [
            [
                *(r["options"].get(d, "") for d in dims),
                *(r[k] for k in ids),
                r["price"],
                r["was"],
                r["availability"],
            ]
            for r in block["rows"]
        ]
        heading = "### Variants\n\n"
        if block.get("prices"):
            heading += f"Prices: {_cell(block['prices'])}\n\n"
        return heading + _table(cols, rows)
    if kind == "table":
        head = f"### Table: {_cell(block['caption'])}" if block["caption"] else "### Table"
        width = max([len(block["columns"]), *(len(r) for r in block["rows"])] or [0])
        cols = list(block["columns"]) + [""] * (width - len(block["columns"]))
        rows = [list(r) + [""] * (width - len(r)) for r in block["rows"]]
        return f"{head}\n\n" + (_table(cols, rows) if width else "(empty)")
    if kind == "links":
        return "### Links\n\n" + _table(
            ["text", "href"], [[i["text"], i["href"]] for i in block["items"]]
        )
    if kind == "images":
        return "### Images\n\n" + _table(
            ["alt", "src", "ocr"], [[i["alt"], i["src"], i["ocr"]] for i in block["items"]]
        )
    raise ValueError(f"unknown block type {kind!r}")


def _shown(block: dict[str, Any], named: set[str], body: str) -> bool:
    """Whether the Markdown format shows a block that the JSON format carries.

    A links block repeats the body's own links, so it shows only when fields names
    it. A table block whose every cell is already in the body (the converter wrote
    the same table) is left out unless named; a route's table shows.
    """
    kind = block["type"]
    if kind in named:
        return True
    if kind == "links":
        return False
    if kind == "table":
        cells = [c for row in [block["columns"], *block["rows"]] for c in row if c]
        return not cells or not all(c in body or _cell(c) in body for c in cells)
    return True


def _evidence_markdown(evidence: dict[str, Any]) -> str:
    rows = []
    for name, observation in evidence["fields"].items():
        if observation["state"] == "missing" and name not in evidence["required"]:
            continue
        value = observation["value"]
        sources = ", ".join(observation["sources"])
        if isinstance(value, list) and value:
            for index, record in enumerate(value):
                rows.append(
                    [
                        name if index == 0 else "",
                        observation["state"] if index == 0 else "",
                        {key: item for key, item in record.items() if item},
                        sources if index == 0 else "",
                    ]
                )
        else:
            rows.append([name, observation["state"], "[]" if value == [] else value, sources])
        for alternative in observation.get("alternatives", ()):
            rows.append([name, "alternative", alternative["value"], alternative["source"]])
    return (
        "\n## Extracted evidence\n\n" + _table(["Field", "State", "Value", "Source"], rows)
        if rows
        else ""
    )


def _front_matter(doc: dict[str, Any]) -> str:
    # next_cursor only when there is a next page.
    meta = [k for k in FRONT_MATTER if k in doc and (k != "next_cursor" or doc[k])]
    lines = [f"{k}: {json.dumps(doc[k], ensure_ascii=False, allow_nan=False)}" for k in meta]
    return "---\n" + "\n".join(lines) + "\n---\n\n"


def _markdown_payload(doc: dict[str, Any], named: set[str], body: str) -> str:
    parts = []
    if "markdown" in doc:
        parts.append(doc["markdown"])
    shown = [b for b in doc.get("blocks", []) if _shown(b, named, body)]
    if shown:
        separator = "\n" if parts and parts[-1] and not parts[-1].endswith("\n") else ""
        parts.append(separator + "## Blocks\n\n" + "\n\n".join(block_markdown(b) for b in shown))
    if evidence := doc.get("extraction"):
        if table := _evidence_markdown(evidence):
            parts.append(table)
    if available := doc.get("available_on_request"):
        lines = ["\n## Available on request", f"Result `{available['result']}`"]
        for item in available["items"]:
            media = f" | {item['content_type']}" if item["content_type"] else ""
            size = f" | {item['size']} B" if item["size"] is not None else ""
            lines.append(
                f"- `{item['id']}` {_cell(item['name'])} | {item['availability']}{media}{size}"
            )
        if available["omitted"] or available["scan_limited"]:
            qualifier = "At least " if available["scan_limited"] else ""
            lines.append(f"{qualifier}{available['omitted']} omitted.")
        parts.append("\n".join(lines))
    if payload := doc.get("payload"):
        parts.append(
            f"\nPayload `{payload['result']}/{payload['id']}` | {_cell(payload['source'])}"
            f" | {payload['captured_at']} | {payload['parser']}"
        )
    if download := doc.get("download"):
        parts.append(
            f"\n## Download\n{_cell(download['filename'])} | {download['size']} B"
            f" | {download['content_type']}\n\n"
            f"```sh\n{download['curl']}\n```"
        )
    return "\n".join(parts)


# ---------------------------------------------------------------- render


def _render_bounded(env: Envelope, opts: RenderOpts, entry: str | None, limit: int) -> Rendered:
    view = dataclasses.replace(opts, max_response_bytes=None)

    def answer(result: Envelope, page: RenderOpts) -> Rendered:
        return _render_view(result, page, entry, evidence_chars=opts.max_chars, markdown_source=env)

    initial = answer(env, view)

    def fits(result: Rendered) -> bool:
        return sum(len(text.encode()) for text in result.texts) <= limit

    if fits(initial):
        return initial
    reduced = dataclasses.replace(
        env,
        blocks=[],
        truncated=True,
        warnings=[*env.warnings, "Response limited by max_response_bytes"],
    )
    minimum = dataclasses.replace(view, max_chars=1)
    if not fits(answer(reduced, minimum)):
        reduced.extraction = None
    while not fits(answer(reduced, minimum)):
        listing = reduced.available_on_request
        if listing is None:
            raise InputError("Selected result metadata exceeds max_response_bytes")
        reduced.available_on_request = (
            dataclasses.replace(listing, items=listing.items[:-1], omitted=listing.omitted + 1)
            if listing.items
            else None
        )
    size = max(1, min(initial.chars, limit))
    while True:
        bounded = dataclasses.replace(view, max_chars=size)
        result = answer(reduced, bounded)
        if fits(result):
            break
        size = max(1, size // 2)

    if "json" not in view.formats:
        return result
    for block in env.blocks:
        whole = dataclasses.replace(reduced, blocks=[*reduced.blocks, block])
        candidate = answer(whole, bounded)
        if fits(candidate):
            reduced, result = whole, candidate
            continue
        if isinstance(block, (Table, Variants)):
            key, records = "rows", block.rows
        elif isinstance(block, (Links, Images)):
            key, records = "items", block.items
        else:
            break
        low, high = 1, len(records) - 1
        while low <= high:
            count = (low + high) // 2
            prefix = dataclasses.replace(block, **{key: records[:count]})
            candidate = answer(
                dataclasses.replace(reduced, blocks=[*reduced.blocks, prefix]), bounded
            )
            if fits(candidate):
                result = candidate
                low = count + 1
            else:
                high = count - 1
        break
    return result


def render(env: Envelope, opts: RenderOpts, entry: str | None = None) -> Rendered:
    """Render env as opts ask. entry: Hit.ref of the stored result (S2.3), for
    next_cursor; None when env was not cached, and then no cursor is given out.

    Raises cursor.CursorExpired when opts.cursor pages through another entry or an
    older copy of this one, and cursor.BadCursor when it was made for other sections.
    """
    limit = opts.max_response_bytes
    if limit is not None:
        return _render_bounded(env, opts, entry, limit)
    return _render_view(env, opts, entry, evidence_chars=opts.max_chars)


def _render_view(
    env: Envelope,
    opts: RenderOpts,
    entry: str | None,
    *,
    evidence_chars: int | None,
    markdown_source: Envelope | None = None,
) -> Rendered:
    full = env.markdown
    warnings = list(env.warnings)
    body = full
    if opts.sections:
        body, missing = sections_mod.select(full, opts.sections)
        if missing:
            names = ", ".join(json.dumps(m, ensure_ascii=False, allow_nan=False) for m in missing)
            heads = sections_mod.outline(full)
            known = "; headings: " + " | ".join(heads) if heads else "; the page has no headings"
            warnings.append(f"no section matches {names}{known}"[:WARNING_MAX])
    skey = opts.cursor_variant + cursor_mod.sections_key(opts.sections)
    c = cursor_mod.decode(opts.cursor) if opts.cursor is not None else None
    start = c.offset if c else 0
    keep, kinds = _keys(opts.fields)

    def project(doc: dict[str, Any], keys: set[str]) -> dict[str, Any]:
        view = {k: v for k, v in doc.items() if k in keys}
        if "blocks" in view and kinds is not None:
            view["blocks"] = [b for b in view["blocks"] if b["type"] in kinds]
        return view

    source = to_json(env)
    extras = {"blocks", "extraction", "available_on_request"}
    json_keep = keep - extras if start and opts.fields is None else keep
    doc = project(source, json_keep)
    stream = body
    page_start = start
    total = len(full)
    markdown = "markdown" in opts.formats
    if markdown:
        md_source = (
            to_json(markdown_source)
            if markdown_source is not None and markdown_source is not env
            else source
        )
        legacy = c is not None and c.sections == skey and start > 0
        md_doc = project(md_source, json_keep if legacy else keep)
        if "markdown" in md_doc:
            md_doc["markdown"] = body
        elif legacy:
            page_start = 0
        named = set(BLOCK_TYPES) if opts.fields and "blocks" in opts.fields else set()
        named |= {f.split(".", 1)[1] for f in opts.fields or () if f.startswith("blocks.")}
        stream = _markdown_payload(
            md_doc, named, " ".join(full.split()) if md_doc.get("blocks") else ""
        )
        total = len(stream) + (len(full) - len(body) if "markdown" in md_doc else 0)

    # Body-only cursors retain their existing meaning. A cursor into the
    # assembled Markdown view also binds the field projection.
    stream_key = skey
    if markdown and stream != body:
        stream_key += ":markdown:" + cursor_mod.sections_key(tuple(sorted(opts.fields or ())))
    if c is not None:
        cursor_mod.check(c, entry, env.cached_at, skey if c.sections == skey else stream_key)
        if start > len(body if c.sections == skey else stream):
            raise cursor_mod.BadCursor("cursor points past the end of this result")
    end = sections_mod.cut(stream, page_start, opts.max_chars)
    page = stream[page_start:end]
    more = end < len(stream)
    next_cursor = None
    if more and entry is not None and env.cached_at:
        next_cursor = cursor_mod.encode(Cursor(entry, env.cached_at, end, stream_key))

    truncated = env.truncated or more
    if (
        "json" in opts.formats
        and evidence_chars is not None
        and (evidence := doc.get("extraction"))
        and len(json.dumps(evidence, ensure_ascii=False)) > evidence_chars
    ):
        del doc["extraction"]
        warnings.append("Extracted evidence omitted by max_chars")
        truncated = True
    body_page = body[start:end]
    paging = dict(truncated=truncated, next_cursor=next_cursor)
    doc.update(
        {
            k: v
            for k, v in dict(
                paging,
                markdown=body_page,
                chars=len(body_page),
                chars_total=len(full),
                warnings=warnings,
            ).items()
            if k in doc
        }
    )
    md_meta = {k: v for k, v in source.items() if k in keep and k in FRONT_MATTER}
    md_meta.update(
        {
            k: v
            for k, v in dict(paging, chars=len(page), chars_total=total, warnings=warnings).items()
            if k in md_meta or (k in PAGING and (opts.max_chars is not None or c is not None))
        }
    )

    def texts() -> list[str]:
        out = []
        for f in opts.formats:
            if f == "markdown":
                out.append(_front_matter(md_meta) + page)
            else:
                out.append(json.dumps(doc, ensure_ascii=False, allow_nan=False))
        return out

    # tokens_est covers the texts as returned; it leaves out its own few digits.
    if "tokens_est" in doc:
        doc["tokens_est"] = 0
        md_meta["tokens_est"] = 0
    first = texts()
    est = sum(tokens_est(len(t), f) for t, f in zip(first, opts.formats, strict=True))
    if "tokens_est" in doc:
        doc["tokens_est"] = est
        md_meta["tokens_est"] = est
        first = texts()
    return Rendered(first, opts.formats, len(page), total, truncated, next_cursor, est, warnings)
