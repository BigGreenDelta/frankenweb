"""The cursor encoding and the envelope JSON Schema."""

import base64
import dataclasses
import json
import typing

import jsonschema
import pytest

from frankenweb.envelope import cursor as c
from frankenweb.envelope import schema
from frankenweb.envelope import types as t
from frankenweb.envelope.render import to_json

REF = "f" * 64 + "." + "1" * 16
CUR = t.Cursor(REF, "2026-12-12T09:00:00Z", 42, "s1")


def _forge(payload: object) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{c.PREFIX}.{raw}.{c._sum(raw)}"


# ---------------------------------------------------------------- cursor


def test_round_trip_and_opaque_shape():
    text = c.encode(CUR)
    assert c.decode(text) == CUR
    assert text.startswith("fw1.") and text.count(".") == 2 and REF not in text
    assert c.decode(c.encode(t.Cursor(REF, "", 0))) == t.Cursor(REF, "", 0, "")


@pytest.mark.parametrize(
    "entry",
    [
        "",
        "a" * 64,
        REF[:-1],
        REF + "0",
        "https://x.test/p",
        "session alice",
        "a/b",
        "c=1",
        "x" * 129,
        "é",
    ],
)
def test_entry_must_be_an_opaque_key(entry):
    with pytest.raises(ValueError, match="opaque cache key"):
        c.encode(t.Cursor(entry, "t", 0))


def test_negative_offset_is_refused():
    with pytest.raises(ValueError, match="negative"):
        c.encode(t.Cursor(REF, "t", -1))


def test_damaged_cursors_are_bad():
    text = c.encode(CUR)
    head, payload, check = text.split(".")
    flipped = payload[:-1] + ("A" if payload[-1] != "A" else "B")
    for bad in [
        "",
        "fw1",
        text + ".x",
        f"fw2.{payload}.{check}",
        f"{head}.{flipped}.{check}",
        f"{head}.{payload}.{'0' * 12}",
        "x" * (c.MAX_LEN + 1),
        _forge([REF, "t", 1]),  # three parts
        _forge([REF, "t", "1", ""]),  # offset not an int
        _forge([REF, "t", True, ""]),  # bool is not an offset
        _forge([REF, "t", -1, ""]),
        _forge(["e/x", "t", 1, ""]),  # entry outside the charset
        _forge([1, "t", 1, ""]),
        _forge([REF, 1, 1, ""]),
        _forge([REF, "t", 1, None]),
        _forge({"entry": "e"}),  # not a list
    ]:
        with pytest.raises(c.BadCursor, match="not a next_cursor"):
            c.decode(bad)
    raw = base64.urlsafe_b64encode(b"\xff\xfe").decode().rstrip("=")
    with pytest.raises(c.BadCursor):
        c.decode(f"fw1.{raw}.{c._sum(raw)}")
    with pytest.raises(c.BadCursor):
        c.decode(f"fw1.!!!.{c._sum('!!!')}")
    with pytest.raises(c.BadCursor):
        c.decode(typing.cast(str, 3))


def test_check():
    c.check(CUR, CUR.entry, CUR.cached_at, CUR.sections)
    with pytest.raises(c.CursorExpired, match="^cursor expired: the cached result"):
        c.check(CUR, None, CUR.cached_at, CUR.sections)
    with pytest.raises(c.CursorExpired, match="gone"):
        c.check(CUR, "k:other", CUR.cached_at, CUR.sections)
    with pytest.raises(c.CursorExpired, match="fetched again"):
        c.check(CUR, CUR.entry, "2026-12-13T00:00:00Z", CUR.sections)
    with pytest.raises(c.CursorExpired, match="fetched again"):
        c.check(CUR, CUR.entry, None, CUR.sections)
    with pytest.raises(c.BadCursor, match="other sections"):
        c.check(CUR, CUR.entry, CUR.cached_at, "")
    assert issubclass(c.CursorExpired, c.CursorError) and issubclass(c.BadCursor, c.CursorError)


def test_sections_key():
    assert c.sections_key(None) == c.sections_key(()) == ""
    a, b = c.sections_key(("A", "B")), c.sections_key(("B", "A"))
    assert a and len(a) == 12 and a != b and a == c.sections_key(("A", "B"))


# ---------------------------------------------------------------- schema


def full_envelope() -> t.Envelope:
    return t.Envelope(
        url="u",
        final_url="u",
        status="partial",
        engine=t.EngineRef("e", "1", "g", "http"),
        cached_at="c",
        expires_at="x",
        next_cursor="n",
        cost=t.Cost("paid", 1.0, 2.5),
        blocks=[
            t.ProductFacts(t.Price(1.0, "GBP"), 4.0, "a", "s", "d"),
            t.ProductFacts(),
            t.Variants(["C"], [t.VariantRow({"C": "r"}, "A", t.Price(1, "GBP"), None, "x")]),
            t.Table("c", ["a"], [["1"]]),
            t.Links([t.LinkItem("t", "h")]),
            t.Images([t.ImageItem("s", "a", "o")]),
        ],
    )


def test_the_schema_is_valid_and_matches_the_json():
    s = schema.envelope_schema()
    jsonschema.Draft202012Validator.check_schema(s)
    v = jsonschema.Draft202012Validator(s)
    v.validate(to_json(full_envelope()))
    v.validate(to_json(t.Envelope(url="u", final_url="u")))
    v.validate({"url": "u", "schema_version": 1})
    assert s["$id"] == schema.SCHEMA_URI == "frankenweb://schema/envelope"
    assert s["required"] == ["url", "schema_version"]


@pytest.mark.parametrize(
    "change",
    [
        {"status": "fine"},
        {"schema_version": 2},
        {"cost": {"cost_class": "free", "wall_s": 0, "credits": 0}},
        {"extra": 1},
        {"chars": 1.5},
        {"truncated": "no"},
        {"blocks": [{"type": "links", "items": [{"text": "t"}]}]},
        {"blocks": [{"type": "video"}]},
        {"engine": {"id": "e", "version": "1", "generation": "g"}},
    ],
)
def test_the_schema_refuses_wrong_shapes(change):
    v = jsonschema.Draft202012Validator(schema.envelope_schema())
    with pytest.raises(jsonschema.ValidationError):
        v.validate(to_json(full_envelope()) | change)
    with pytest.raises(jsonschema.ValidationError):
        v.validate({"final_url": "u", "schema_version": 1})


def test_the_results_wrapper():
    s = schema.envelope_schema()
    wrapper = {"$schema": s["$schema"], "$defs": s["$defs"], "$ref": "#/$defs/Results"}
    jsonschema.Draft202012Validator.check_schema(wrapper)
    assert s["$defs"]["Results"]["properties"]["results"]["items"] == {"$ref": "#"}


def test_every_dataclass_field_is_in_the_schema_and_back():
    """Drift guard: a field added to types.py shows up in the schema, renames aside."""
    s = schema.envelope_schema()
    defs = s["$defs"]
    assert set(s["properties"]) == {f.name for f in dataclasses.fields(t.Envelope)}
    for cls in (t.EngineRef, t.Cost, t.Price, t.VariantRow, t.LinkItem, t.ImageItem):
        names = {schema.RENAMES.get((cls, f.name), f.name) for f in dataclasses.fields(cls)}
        assert set(defs[cls.__name__]["properties"]) == names, cls
    assert "class" in defs["Cost"]["properties"] and "cost_class" not in defs["Cost"]["properties"]
    members = typing.get_args(t.Block.__value__)
    assert {m.__name__ for m in members} <= set(defs)
    assert tuple(schema.block_schemas()) == t.BLOCK_TYPES


def test_block_schemas_stand_alone():
    for kind, s in schema.block_schemas().items():
        jsonschema.Draft202012Validator.check_schema(s)
        v = jsonschema.Draft202012Validator(s)
        for block in to_json(full_envelope())["blocks"]:
            if block["type"] == kind:
                v.validate(block)
        assert s["properties"]["type"] == {"const": kind}
        optional = {
            "other_price",
            "attributes",
            "specifications",
            "rating_scale",
            "rating_count",
            "review_rating",
            "review_rating_scale",
            "reviewer",
        }
        optional = optional if kind == "product_facts" else set()
        assert set(s["required"]) == set(s["properties"]) - optional


def test_unsupported_types_fail_loudly():
    with pytest.raises(TypeError, match="no JSON Schema"):
        schema._Builder().of(bytes)
    assert schema._Builder().of(dict[str, int]) == {
        "type": "object",
        "additionalProperties": {"type": "integer"},
    }


# ---------------------------------------------------------------- from_json (the cache's way back)


def test_from_json_round_trips_through_json_text():
    from frankenweb.envelope.render import from_json

    for env in (full_envelope(), t.Envelope(url="u", final_url="u")):
        doc = json.loads(json.dumps(to_json(env)))
        assert from_json(doc) == env
    assert from_json({"url": "u", "final_url": "v"}) == t.Envelope(url="u", final_url="v")


@pytest.mark.parametrize(
    ("change", "msg"),
    [
        ({"schema_version": 2}, "schema_version"),
        ({"blocks": [{"type": []}]}, "not one of"),
        ({"cost": {"credits": float("inf")}}, "finite"),
        ({"cost": {"wall_s": float("nan")}}, "finite"),
        ({"extra": 1}, "unknown keys"),
        ({"chars": "3"}, "envelope.chars: str is not int"),
        ({"truncated": 1}, "is not bool"),
        ({"chars": True}, "is not int"),
        ({"status": "fine"}, "not one of"),
        ({"cost": {"cost_class": "free"}}, "unknown keys"),
        ({"cost": {"class": "free", "credits": True}}, "is not float"),
        ({"engine": "x"}, "an object expected"),
        ({"blocks": [{"type": "video"}]}, "not one of"),
        ({"blocks": [{"type": "links", "items": [{"text": "t"}]}]}, "missing"),
        ({"blocks": {}}, "a list expected"),
        ({"blocks": [{"type": "variants", "rows": [{"options": []}]}]}, "an object expected"),
    ],
)
def test_from_json_is_strict(change, msg):
    from frankenweb.envelope.render import from_json, restore_cursor

    with pytest.raises(c.CursorExpired):
        restore_cursor(to_json(full_envelope()) | change)
    with pytest.raises(ValueError, match=msg):
        from_json(to_json(full_envelope()) | change)


def test_cursor_restore_requires_the_full_cache_shape():
    from frankenweb.envelope.render import restore_cursor

    for key in to_json(full_envelope()):
        doc = to_json(full_envelope())
        del doc[key]
        with pytest.raises(c.CursorExpired):
            restore_cursor(doc)


@pytest.mark.parametrize("count", [1, 7])
def test_cursor_requires_variant_attribution_and_every_sku(count: int) -> None:
    from frankenweb.envelope.render import restore_cursor

    env = full_envelope()
    env.blocks = [
        t.Variants(
            dimensions=["Size"] if count > 1 else [],
            rows=[
                t.VariantRow(
                    options={"Size": str(i)} if count > 1 else {},
                    price=t.Price(12.5, "GBP"),
                    sku=f"00{i}",
                )
                for i in range(count)
            ],
            prices="logged in",
        )
    ]
    validator = jsonschema.Draft202012Validator(schema.envelope_schema())
    doc = to_json(env)
    validator.validate(doc)
    assert restore_cursor(doc) == env
    for target, key in [
        (doc["blocks"][0], "prices"),
        *((row, "sku") for row in doc["blocks"][0]["rows"]),
    ]:
        value = target.pop(key)
        assert not validator.is_valid(doc)
        with pytest.raises(c.CursorExpired):
            restore_cursor(doc)
        target[key] = value


def test_cursor_requires_all_nested_schema_fields() -> None:
    from frankenweb.envelope.render import restore_cursor

    doc = to_json(full_envelope())
    variants = doc["blocks"][2]
    validator = jsonschema.Draft202012Validator(schema.envelope_schema())
    for obj in (
        doc["engine"],
        doc["cost"],
        *doc["blocks"],
        doc["blocks"][0]["price"],
        variants["rows"][0],
        variants["rows"][0]["price"],
        doc["blocks"][4]["items"][0],
        doc["blocks"][5]["items"][0],
    ):
        for key in list(obj):
            value = obj.pop(key)
            assert not validator.is_valid(doc)
            with pytest.raises(c.CursorExpired):
                restore_cursor(doc)
            obj[key] = value
    assert restore_cursor(doc) == full_envelope()
