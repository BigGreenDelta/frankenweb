import tomllib

from frankenweb.tomlw import dumps


def test_roundtrip():
    data = {
        "schema": 1,
        "generated": "2026-12-12T00:00:00Z",
        "groups": {"core": {"uv_lock_sha256": "ab", "ok": True}},
        "engines": {"x-y": {"resolved": 'q"uote', "list": [1, "a"], "t": {"k": "v"}}},
    }
    text = dumps(data, "# header")
    assert text.startswith("# header\n")
    assert tomllib.loads(text) == data
