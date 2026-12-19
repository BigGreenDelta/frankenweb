"""JSON Schema of the envelope and its typed blocks (plan 8.2, 8.3).

Built from the dataclasses in types.py, so the schema and the types cannot drift
apart. The MCP server (S2.5) serves envelope_schema() as the resource SCHEMA_URI;
the tools carry no outputSchema.

The schema describes the JSON format as render() returns it: Cost.cost_class is
"class", and because fields can leave parts out, only "url" and "schema_version"
are required at the top. Block fields are required except optional offer details.
"""

import dataclasses
import types
import typing
from typing import Any, Literal

from .types import (
    ENVELOPE_SCHEMA_VERSION,
    OPTIONAL_OFFER_FIELDS,
    Block,
    Cost,
    Envelope,
    ExtractedField,
    Results,
)

SCHEMA_URI = "frankenweb://schema/envelope"
DIALECT = "https://json-schema.org/draft/2020-12/schema"
RENAMES = {(Cost, "cost_class"): "class"}
TOP_REQUIRED = ("url", "schema_version")


class _Builder:
    def __init__(self) -> None:
        self.defs: dict[str, dict[str, Any]] = {}

    def of(self, tp: Any) -> dict[str, Any]:
        if isinstance(tp, typing.TypeAliasType):
            return self.of(tp.__value__)
        origin = typing.get_origin(tp)
        args = typing.get_args(tp)
        if tp is str:
            return {"type": "string"}
        if tp is bool:
            return {"type": "boolean"}
        if tp is int:
            return {"type": "integer"}
        if tp is float:
            return {"type": "number"}
        if tp is type(None):
            return {"type": "null"}
        if origin is Literal:
            return {"enum": list(args)} if len(args) > 1 else {"const": args[0]}
        if origin in (types.UnionType, typing.Union):
            return {"anyOf": [self.of(a) for a in args]}
        if origin is list:
            return {"type": "array", "items": self.of(args[0])}
        if origin is dict and args[0] is str:
            return {"type": "object", "additionalProperties": self.of(args[1])}
        if dataclasses.is_dataclass(tp) and isinstance(tp, type):
            return self.ref(tp)
        raise TypeError(f"no JSON Schema for {tp!r}")

    def ref(self, cls: type) -> dict[str, Any]:
        name = cls.__name__
        if name not in self.defs:
            self.defs[name] = {}  # placeholder against recursion
            self.defs[name] = self.object(cls)
        return {"$ref": f"#/$defs/{name}"}

    def object(self, cls: type, required: tuple[str, ...] | None = None) -> dict[str, Any]:
        hints = typing.get_type_hints(cls)
        props: dict[str, Any] = {}
        for f in dataclasses.fields(typing.cast(Any, cls)):
            props[RENAMES.get((cls, f.name), f.name)] = self.of(hints[f.name])
        return {
            "type": "object",
            "properties": props,
            "required": (
                [
                    name
                    for name in props
                    if (cls, name) != (ExtractedField, "alternatives")
                    and name not in OPTIONAL_OFFER_FIELDS.get(cls, ())
                ]
                if required is None
                else list(required)
            ),
            "additionalProperties": False,
        }


def block_schemas() -> dict[str, dict[str, Any]]:
    """The schema of each block type, by its "type" value."""
    b = _Builder()
    out = {}
    for member in typing.get_args(Block.__value__):
        schema = b.object(member)
        out[schema["properties"]["type"]["const"]] = {
            "$schema": DIALECT,
            **schema,
            "$defs": dict(b.defs),
        }
    return out


def envelope_schema() -> dict[str, Any]:
    b = _Builder()
    top = b.object(Envelope, TOP_REQUIRED)
    top["properties"]["schema_version"] = {"const": ENVELOPE_SCHEMA_VERSION}
    results = b.object(Results)
    results["properties"]["results"] = {"type": "array", "items": {"$ref": "#"}}
    b.defs["Results"] = results
    return {
        "$schema": DIALECT,
        "$id": SCHEMA_URI,
        "title": f"frankenweb result envelope, schema_version {ENVELOPE_SCHEMA_VERSION}",
        "description": (
            "One result of a reading tool in the json format. fields can leave parts "
            "out; multi-URL calls return $defs/Results."
        ),
        **top,
        "$defs": b.defs,
    }
