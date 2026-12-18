"""The launcher and both cores use the same fixed, versioned case list."""

import hashlib
import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STOPS = {"aliexpress-slider", "amazon-soft-block"}
CHECKS = {
    "fragment-links-keep-path",
    "no-zip-bytes",
    "raw-passthrough",
    "parsed-locally",
    "not-page-frame",
    "whose-prices-line",
    "sku-table",
    "description-image-ocr",
    "comment-depth",
    "post-count",
    "story-count",
    "quote-count",
    "file-list",
    "counts",
    "paginates",
    "sections",
}
ASSERTIONS = {
    "status",
    "min_chars",
    "must_contain",
    "must_not_contain",
    "content_type",
    "final_url_contains",
    "blocks",
    "checks",
    "winners",
    "forbid_steps",
    "cost",
    "max_wall_s",
}
DEFAULT_BUDGET = 120
RUN_TIMEOUT = 10800
type Case = dict[str, Any]


def valid_args(case: Case) -> bool:
    args = case.get("args", {})
    if not isinstance(args, dict):
        return False
    match case.get("tool", "crawl"):
        case "crawl":
            return not args or (
                case["kind"] == "aliexpress-product"
                and set(args) == {"ocr"}
                and type(args["ocr"]) is bool
            )
        case "reddit_thread":
            return set(args) == {"comment_limit", "max_depth"} and all(
                type(n) is int and n > 0 for n in args.values()
            )
        case "reddit_posts":
            return (
                set(args) == {"subreddit", "sort", "limit"}
                and isinstance(args["subreddit"], str)
                and args["sort"] == "hot"
                and type(args["limit"]) is int
                and 1 <= args["limit"] <= 100
            )
        case _:
            return False


def seconds(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


@dataclass(frozen=True)
class Corpus:
    digest: str
    cases: dict[str, Case]
    cap: int
    pace: dict[str, float]


def load(defaults: Path) -> Corpus:
    """CI validates the bundled file against schema.json. Enforce policy again here."""
    raw = (defaults / "corpus" / "corpus.toml").read_bytes()
    doc = tomllib.loads(raw.decode())
    run = doc["run"]
    cap, pace = run["max_live_runs_per_day"], run["pace_s"]
    if (
        set(doc) != {"schema", "case", "run"}
        or type(doc["schema"]) is not int
        or doc["schema"] != 1
        or set(run) != {"max_live_runs_per_day", "pace_s", "free_steps_only", "stop_on"}
        or run["free_steps_only"] is not True
        or type(cap) is not int
        or cap not in (1, 2)
        or sorted(run["stop_on"]) != sorted(STOPS)
        or not isinstance(pace, dict)
        or "default" not in pace
        or not all(seconds(n) for n in pace.values())
        or not doc["case"]
    ):
        raise ValueError("invalid corpus policy")
    cases = {}
    for case in doc["case"]:
        key, exp = case["id"], case["expect"]
        if (
            not re.fullmatch("[a-z0-9][a-z0-9-]{1,62}", key)
            or key in cases
            or set(case)
            - {
                "id",
                "kind",
                "url",
                "tool",
                "args",
                "session",
                "smoke",
                "live_only",
                "live_only_reason",
                "note",
                "expect",
                "fixture",
            }
            or not case["url"].startswith("https://")
            or set(exp) - ASSERTIONS
            or exp["cost"] != "free"
            or not seconds(exp.get("max_wall_s", DEFAULT_BUDGET))
            or any(c["name"] not in CHECKS for c in exp.get("checks", []))
            or case.get("session", "none") not in ("none", "amazon", "aliexpress")
            or not valid_args(case)
        ):
            raise ValueError("invalid corpus case")
        cases[key] = case
    return Corpus(hashlib.sha256(raw).hexdigest(), cases, cap, pace)
