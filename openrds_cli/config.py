"""The CLI's own settings file, ~/.config/openrds/config (TOML; $XDG_CONFIG_HOME/openrds/config when that is set):

    location = "metro1"        # where a create goes when neither --location nor OPENRDS_LOCATION names one

Only `location` so far. An absent file is no settings; a file that does not parse, or has a setting of the wrong
type, is an error that names it: a typo should not silently send a database somewhere else."""
from __future__ import annotations

import os
import pathlib
import tomllib
from typing import Optional


class ConfigError(Exception):
    pass


def path() -> pathlib.Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return pathlib.Path(base) / "openrds" / "config"


def load() -> dict:
    p = path()
    try:
        raw = p.read_text()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise ConfigError(f"cannot read {p}: {e.strerror}") from e
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{p} is not valid TOML: {e}") from e
    if "location" in data and not (isinstance(data["location"], str) and data["location"]):
        raise ConfigError(f'{p}: location must be a name in quotes, e.g. location = "metro1"')
    return data


def location() -> Optional[str]:
    return load().get("location")
