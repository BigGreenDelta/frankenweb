"""Where frankenweb keeps its files.

Inside the container every path comes from an FW_* variable set in the image.
A plain uv run on a Linux box falls back to XDG locations. The defaults
directory holds the repo side (engines.toml, engines.lock, the core project
and the native locks); the local directory holds his side (*.local.*).
"""

import os
from dataclasses import dataclass
from pathlib import Path


def _xdg(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / fallback)


def _find_repo_root(start: Path) -> Path | None:
    for d in (start, *start.parents):
        if (d / "engines.toml").is_file() and (d / "pyproject.toml").is_file():
            return d
    return None


@dataclass(frozen=True)
class Paths:
    defaults: Path  # repo side: engines.toml, engines.lock, pyproject.toml, uv.lock, engines/
    local: Path  # his side: engines.local.toml, engines.local.lock, groups/, mise/
    store: Path  # content-addressed store and generations
    cache: Path  # fetch cache (S2)
    data: Path  # stats.sqlite
    run: Path  # control sockets

    @property
    def gen_dir(self) -> Path:
        return self.store / "gen"

    @property
    def engines_dir(self) -> Path:
        return self.store / "engines"

    @property
    def control_sock(self) -> Path:
        return self.run / "control.sock"

    @property
    def core_sock(self) -> Path:
        return self.run / "core.sock"

    @property
    def stats_db(self) -> Path:
        return self.data / "stats.sqlite"


def resolve() -> Paths:
    env = os.environ
    if env.get("FW_DEFAULTS"):
        defaults = Path(env["FW_DEFAULTS"])
    else:
        defaults = _find_repo_root(Path.cwd()) or Path("/usr/share/frankenweb")
    data_home = _xdg("XDG_DATA_HOME", ".local/share") / "frankenweb"
    return Paths(
        defaults=defaults,
        local=Path(env.get("FW_LOCAL") or _xdg("XDG_CONFIG_HOME", ".config") / "frankenweb"),
        store=Path(env.get("FW_STORE") or data_home / "store"),
        cache=Path(env.get("FW_CACHE") or _xdg("XDG_CACHE_HOME", ".cache") / "frankenweb"),
        data=Path(env.get("FW_DATA") or data_home / "data"),
        run=Path(
            env.get("FW_RUN")
            or Path(env.get("XDG_RUNTIME_DIR") or f"/tmp/frankenweb-{os.getuid()}") / "frankenweb"  # noqa: S108
        ),
    )
