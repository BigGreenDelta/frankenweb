"""Private case authentication. Each child gets its own key over an inherited fd."""

import hmac
import json
import os
from dataclasses import dataclass, field

from ..secrets import frame, read_frame

FD = "FW_CORPUS_FD"


def pipe(key: bytes) -> int:
    read, write = os.pipe()
    try:
        with os.fdopen(write, "wb") as out:
            out.write(frame(key))
        return read
    except BaseException:
        os.close(read)
        raise


def receive() -> bytes | None:
    value = os.environ.pop(FD, None)
    if value is None:
        return None
    with os.fdopen(int(value), "rb") as source:
        return read_frame(source.fileno())


@dataclass(frozen=True)
class Challenge:
    key: bytes = field(repr=False)
    request: dict

    def tag(self, result: dict, session: str | None, free: bool) -> str:
        if len(self.key) != 32:
            raise ValueError("invalid instance key")
        data = json.dumps(
            ["case-v1", self.request, session, free, result],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        return hmac.digest(self.key, data, "sha256").hex()

    def seal(self, result: dict, session: str | None, free: bool) -> dict:
        return {**result, "proof": self.tag(result, session, free)}

    def verify(self, reply: dict, session: str) -> dict:
        result = reply.copy()
        proof = result.pop("proof", None)
        # A denial has a separate tag. It can never be upgraded to a success.
        free = "cost" not in result["failed"]
        applied = session if free and "profile" not in result["failed"] else None
        if not isinstance(proof, str) or not hmac.compare_digest(
            proof.encode(), self.tag(result, applied, free).encode()
        ):
            raise ValueError("invalid corpus reply")
        return result
