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
        helper = executable.with_name("bn-scout-mcp.exe" if os.name == "nt" else "bn-scout-mcp")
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
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    config = (home / "config.toml").resolve()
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
        if (not isinstance(existing_command, str)
                or os.path.normcase(os.path.normpath(existing_command)) != os.path.normcase(os.path.normpath(command))
                or existing.get("args", []) != args or "url" in existing):
            raise ValueError("Codex already has a different bn-scout entry. Review it in MCP settings.")
        if existing.get("enabled", True) is False:
            raise ValueError("BN-Scout is registered but disabled in Codex's MCP settings.")
        return False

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
