"""Where `openrds login` keeps the token it gets: the macOS Keychain on a Mac, else a file only you can read
(~/.config/openrds/credentials, mode 0600). One token per endpoint. OPENRDS_TOKEN or --token always win."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from typing import Optional

SERVICE = "openrds"


def _file() -> pathlib.Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return pathlib.Path(base) / "openrds" / "credentials"


def _keychain() -> bool:
    return sys.platform == "darwin" and shutil.which("security") is not None \
        and not os.environ.get("OPENRDS_NO_KEYCHAIN")


def _read_file() -> dict:
    try:
        return json.loads(_file().read_text())
    except (OSError, ValueError):
        return {}


def _write_file(data: dict) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Write a sibling temp file and atomically swap it in, so an interrupted write (Ctrl-C, crash, full
    # disk, a concurrent CLI) can never truncate or corrupt the existing credentials for every endpoint.
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".credentials-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load(endpoint: str) -> Optional[str]:
    if _keychain():
        r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", endpoint, "-w"],
                           capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return _read_file().get(endpoint)


def save(endpoint: str, token: str) -> str:
    """Keeps the token; says where."""
    if _keychain():
        r = subprocess.run(["security", "add-generic-password", "-U", "-s", SERVICE, "-a", endpoint, "-w", token],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return "the macOS Keychain"
    data = _read_file()
    data[endpoint] = token
    _write_file(data)
    return str(_file())


def forget(endpoint: str) -> None:
    if _keychain():
        subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", endpoint], capture_output=True)
    data = _read_file()
    if data.pop(endpoint, None) is not None:
        _write_file(data)
