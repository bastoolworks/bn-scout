import tomllib

import pytest

from bn_scout import codex_config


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
