import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from bn_scout import codex_config


@pytest.fixture(autouse=True)
def isolated_codex_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "home"))


@pytest.mark.parametrize("original", [
    '# Retain the rest of the settings\nmodel = "existing"\n\n[mcp_servers.other]\ncommand = "other"\n',
    'model = "existing"\nmcp_servers = { other = { command = "other" } } # Keep both servers\n',
])
def test_register_codex_preserves_settings_and_is_idempotent(tmp_path, monkeypatch, original):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    command = r"C:\Program Files\BN-Scout\bn-scout-mcp.exe"
    monkeypatch.setattr(codex_config, "helper_command", lambda: (command, []))
    config = tmp_path / "config.toml"
    config.write_text(original, encoding="utf-8")

    assert codex_config.register_codex()
    updated = config.read_text(encoding="utf-8")
    settings = tomllib.loads(updated)
    assert settings["model"] == "existing"
    assert settings["mcp_servers"] == {"other": {"command": "other"}, "bn-scout": {"command": command}}
    assert next(line for line in original.splitlines() if "#" in line).split("#", 1)[1] in updated
    assert not codex_config.register_codex()
    assert config.read_text(encoding="utf-8") == updated


@pytest.mark.parametrize(("original", "message"), [
    ('[mcp_servers.bn-scout]\ncommand = "another-helper"\n', "different bn-scout entry"),
    ('[mcp_servers.bn-scout]\ncommand = "bn-scout-mcp"\nenabled = false\n', "disabled"),
    ('[mcp_servers\n', "could not be parsed"),
])
def test_register_codex_keeps_existing_conflicting_or_invalid_config(tmp_path, monkeypatch, original, message):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(codex_config, "helper_command", lambda: ("bn-scout-mcp", []))
    config = tmp_path / "config.toml"
    config.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        codex_config.register_codex()

    assert config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(("layout", "enabled", "error"), [
    ("previous", True, None),
    ("previous", False, "disabled"),
    ("different", True, "different bn-scout entry"),
])
def test_windows_package_registers_internal_helper(tmp_path, monkeypatch, layout, enabled, error):
    executable = tmp_path / "BN-Scout" / "BN-Scout.exe"
    helper = executable.parent / "_internal" / "bn-scout-mcp.exe"
    helper.parent.mkdir(parents=True)
    helper.touch()
    monkeypatch.setattr(codex_config, "sys", SimpleNamespace(
        executable=str(executable), platform="win32", frozen=True,
    ))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    config = tmp_path / "config.toml"
    previous = executable.with_name(helper.name) if layout == "previous" else tmp_path / helper.name
    original = (
        f'[mcp_servers.bn-scout]\ncommand = {json.dumps(str(previous))}\n'
        f'enabled = {json.dumps(enabled)}\n'
        '\n[mcp_servers.other]\ncommand = "other"\n'
    )
    config.write_text(original, encoding="utf-8")

    assert codex_config.helper_command() == (str(helper), [])
    if error:
        with pytest.raises(ValueError, match=error):
            codex_config.register_codex()
        assert config.read_text(encoding="utf-8") == original
    else:
        assert codex_config.register_codex()
        assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"] == {
            "bn-scout": {"command": str(helper), "enabled": True},
            "other": {"command": "other"},
        }
        assert not codex_config.register_codex()


def test_register_codex_sets_up_standard_and_active_profiles(tmp_path, monkeypatch):
    active = tmp_path / "active"
    monkeypatch.setenv("CODEX_HOME", str(active))
    monkeypatch.setattr(codex_config, "helper_command", lambda: ("/path/to/bn-scout-mcp", []))
    standard_config = Path.home() / ".codex" / "config.toml"
    active_config = active / "config.toml"
    assert codex_config.register_codex()
    for config in (standard_config, active_config):
        assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["bn-scout"] == {
            "command": "/path/to/bn-scout-mcp",
        }
    standard_config.unlink()
    assert codex_config.register_codex()
    assert not codex_config.register_codex()


def test_register_codex_other_profile_succeeds_when_standard_conflicts(tmp_path, monkeypatch):
    active = tmp_path / "active"
    monkeypatch.setenv("CODEX_HOME", str(active))
    monkeypatch.setattr(codex_config, "helper_command", lambda: ("/path/to/bn-scout-mcp", []))
    standard_config = Path.home() / ".codex" / "config.toml"
    standard_config.parent.mkdir(parents=True)
    original = '[mcp_servers.bn-scout]\ncommand = "custom"\n'
    standard_config.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="standard profile.+different bn-scout entry"):
        codex_config.register_codex()
    assert standard_config.read_text(encoding="utf-8") == original
    active_config = tomllib.loads((active / "config.toml").read_text(encoding="utf-8"))
    assert active_config["mcp_servers"]["bn-scout"]["command"] == "/path/to/bn-scout-mcp"
