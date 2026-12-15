"""Register the local BN-Scout helper in Codex's user settings."""

import os
import sys
from collections.abc import MutableMapping
from pathlib import Path

import tomlkit
from PySide6.QtCore import QFileDevice, QIODevice, QSaveFile
from tomlkit.exceptions import TOMLKitError


def helper_command():
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        helper = (executable.parent / "_internal" / "bn-scout-mcp.exe" if sys.platform == "win32"
                  else executable.with_name("bn-scout-mcp"))
        if not helper.is_file():
            raise OSError("The bundled MCP helper is missing.")
        return str(helper), []
    if executable.name.lower() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    return str(executable), ["-m", "bn_scout.mcp_server"]


def read_config(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def register_codex():
    command, args = helper_command()
    profiles = [("standard profile", Path.home() / ".codex")]
    if custom_home := os.environ.get("CODEX_HOME"):
        profiles.append(("active profile", Path(custom_home).expanduser()))

    visited = set()
    updated = False
    failures = []
    for label, home in profiles:
        try:
            config = (home / "config.toml").resolve()
            if config in visited:
                continue
            visited.add(config)
            if register_codex_config(config, command, args):
                updated = True
        except (OSError, ValueError) as error:
            failures.append(f"{label}: {error}")
    if failures:
        restart = " Reopen Codex for the updated profile." if updated else ""
        raise ValueError(" ".join(failures) + restart)
    return updated


def register_codex_config(config, command, args):
    original = read_config(config)
    try:
        document = tomlkit.parse((original or b"").decode("utf-8"))
    except (UnicodeError, TOMLKitError) as error:
        raise ValueError("Codex's config.toml could not be parsed.") from error
    servers = document.setdefault("mcp_servers", tomlkit.table())
    if not isinstance(servers, MutableMapping):
        raise ValueError("Codex's MCP settings are not a TOML table.")
    if "bn-scout" in servers:
        existing = servers["bn-scout"]
        existing_command = existing.get("command") if isinstance(existing, MutableMapping) else None
        if not isinstance(existing_command, str) or existing.get("args", []) != args or "url" in existing:
            raise ValueError("Codex already has a different bn-scout entry. Review it in MCP settings.")
        registered = Path(os.path.normpath(existing_command))
        helper = Path(os.path.normpath(command))
        old_windows_helper = (sys.platform == "win32" and getattr(sys, "frozen", False)
                              and registered == helper.parent.parent / helper.name)
        if registered != helper and not old_windows_helper:
            raise ValueError("Codex already has a different bn-scout entry. Review it in MCP settings.")
        if existing.get("enabled", True) is False:
            raise ValueError("BN-Scout is registered but disabled in Codex's MCP settings.")
        if registered == helper:
            return False
        existing["command"] = command
    else:
        entry = tomlkit.inline_table() if isinstance(servers, tomlkit.items.InlineTable) else tomlkit.table()
        entry["command"] = command
        if args:
            entry["args"] = args
        servers["bn-scout"] = entry
    content = tomlkit.dumps(document).encode("utf-8")

    config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = QSaveFile(str(config))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(output.errorString())
    if original is None and os.name != "nt":
        if not output.setPermissions(QFileDevice.Permission.ReadOwner | QFileDevice.Permission.WriteOwner):
            output.cancelWriting()
            raise OSError(output.errorString())
    if output.write(content) != len(content):
        output.cancelWriting()
        raise OSError(output.errorString())
    if read_config(config) != original:
        output.cancelWriting()
        raise OSError("Codex's settings changed during registration. Try enabling AI access again.")
    if not output.commit():
        raise OSError(output.errorString())
    return True
