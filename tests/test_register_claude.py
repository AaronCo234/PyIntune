import json
import subprocess

import pytest

import register_claude
from register_claude import ARGUMENTS, NAME, change, config_files, main

COMMAND = r"C:\Program Files\Intune Read-Only MCP\app\venv\Scripts\python.exe"
DESKTOP = [
    "AppData/Roaming/Claude",
    "AppData/Roaming/Claude-3p",
    "AppData/Local/Claude-3p",
    "AppData/Local/Packages/Claude_abc/LocalCache/Roaming/Claude",
    "AppData/Local/Claude-Data/claude_abc",
]


def found(profile):
    return sorted(path.relative_to(profile).as_posix() for path in config_files(profile))


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_finds_every_claude_location(tmp_path):
    for folder in [".claude", *DESKTOP]:
        (tmp_path / folder).mkdir(parents=True)
    expected = [".claude.json", *(f"{folder}/claude_desktop_config.json" for folder in DESKTOP)]
    assert found(tmp_path) == sorted(expected)


def test_skips_people_without_claude(tmp_path):
    (tmp_path / "AppData/Local/Packages/Other_abc").mkdir(parents=True)
    assert found(tmp_path) == []


def test_adds_the_server_and_keeps_everything_else(tmp_path):
    before = {"projects": {"C:/a": {"x": 1}, "c:/A": {"x": 2}}, "name": "Zoë", "mcpServers": {"other": {"command": "x"}}}
    path = write(tmp_path / ".claude.json", before)
    assert change(path, COMMAND, False) == "added to"
    after = read(path)
    assert after["mcpServers"].pop(NAME) == {"type": "stdio", "command": COMMAND, "args": ARGUMENTS}
    assert after == before
    assert change(path, COMMAND, False) == "already in"
    assert [file.name for file in tmp_path.iterdir()] == [".claude.json"]


@pytest.mark.parametrize("content", [None, "", "\ufeff{}"])
def test_creates_or_fills_an_empty_desktop_file(tmp_path, content):
    path = tmp_path / "claude_desktop_config.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    change(path, COMMAND, False)
    assert read(path) == {"mcpServers": {NAME: {"command": COMMAND, "args": ARGUMENTS}}}


def test_update_keeps_the_tenant_settings(tmp_path):
    entry = {"command": "old", "args": [], "env": {"INTUNE_MCP_TENANT_ID": "t"}}
    path = write(tmp_path / "claude_desktop_config.json", {"mcpServers": {NAME: entry}})
    assert change(path, COMMAND, False) == "updated in"
    assert read(path)["mcpServers"][NAME] == {"command": COMMAND, "args": ARGUMENTS, "env": entry["env"]}


def test_remove_takes_out_only_this_server(tmp_path):
    path = write(tmp_path / ".claude.json", {"mcpServers": {NAME: {"command": "x"}, "other": {"command": "y"}}})
    assert change(path, COMMAND, True) == "removed from"
    assert read(path) == {"mcpServers": {"other": {"command": "y"}}}
    assert change(path, COMMAND, True) == "not in"


@pytest.mark.parametrize("content", ["{broken", "[]", '{"mcpServers": []}', '{"mcpServers": {"intune-readonly": {"url": "x"}}}'])
def test_leaves_files_it_does_not_understand(tmp_path, content):
    path = tmp_path / ".claude.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        change(path, COMMAND, False)
    assert path.read_text(encoding="utf-8") == content


def change_while_an_app_saves(monkeypatch, path, saves):
    original = register_claude.read_bytes
    reads = []

    def read_bytes(read):
        reads.append(read)
        if len(reads) % 2 == 0 and len(reads) <= saves * 2:
            write(path, {"saved": len(reads)})
        return original(read)

    monkeypatch.setattr(register_claude, "read_bytes", read_bytes)
    return change(path, COMMAND, False)


def test_keeps_what_an_app_saves_at_the_same_moment(tmp_path, monkeypatch):
    path = write(tmp_path / ".claude.json", {"saved": 0})
    change_while_an_app_saves(monkeypatch, path, 1)
    assert read(path)["saved"] == 2
    assert NAME in read(path)["mcpServers"]


def test_gives_up_on_a_file_that_keeps_changing(tmp_path, monkeypatch):
    path = write(tmp_path / ".claude.json", {"saved": 0})
    with pytest.raises(ValueError, match="keeps changing"):
        change_while_an_app_saves(monkeypatch, path, 99)
    assert read(path) == {"saved": 6}
    assert [file.name for file in tmp_path.iterdir()] == [".claude.json"]


def test_a_cut_off_emoji_is_kept(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text('{"title": "\\ud83d"}', encoding="utf-8")
    change(path, COMMAND, False)
    assert read(path)["title"] == "\ud83d"


@pytest.fixture
def person(tmp_path, monkeypatch):
    for folder in (".claude", "AppData/Roaming/Claude"):
        (tmp_path / folder).mkdir(parents=True)
    monkeypatch.setattr(register_claude, "profiles", lambda: [tmp_path])
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return tmp_path


@pytest.mark.parametrize("content", ["{broken", "[" * 200_000])
def test_one_bad_file_does_not_stop_the_others(person, capsys, content):
    (person / ".claude.json").write_text(content, encoding="utf-8")
    assert main([]) == 1
    assert "was not changed" in capsys.readouterr().out
    assert NAME in read(person / "AppData/Roaming/Claude/claude_desktop_config.json")["mcpServers"]


def test_every_user_gets_it_and_remove_takes_it_out(tmp_path, monkeypatch):
    people = [tmp_path / "a", tmp_path / "b"]
    for folder in people:
        (folder / ".claude").mkdir(parents=True)
    monkeypatch.setattr(register_claude, "profiles", lambda: people)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert main([]) == 0
    assert all(NAME in read(folder / ".claude.json")["mcpServers"] for folder in people)
    assert main(["--remove"]) == 0
    assert [read(folder / ".claude.json") for folder in people] == [{"mcpServers": {}}] * 2


def test_uses_the_claude_code_folder_of_the_person_installing(person, monkeypatch):
    (person / "own").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(person / "own"))
    assert main([]) == 0
    assert NAME in read(person / "own/.claude.json")["mcpServers"]


def test_does_not_follow_a_linked_folder(person, capsys):
    outside = person / "outside"
    outside.mkdir()
    (person / "AppData/Roaming/Claude").rmdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(person / "AppData/Roaming/Claude"), str(outside)], check=True, capture_output=True)
    assert main([]) == 1
    assert "link to another place" in capsys.readouterr().out
    assert list(outside.iterdir()) == []


def test_finds_the_profiles_on_this_pc():
    assert all(path.is_absolute() for path in register_claude.profiles())


def test_a_mistyped_option_changes_nothing(person):
    with pytest.raises(SystemExit):
        main(["-remove"])
    assert not (person / ".claude.json").exists()


def test_a_leftover_temporary_file_is_not_in_the_way(tmp_path):
    (tmp_path / f".claude.json.{NAME}.tmp").write_text("old", encoding="utf-8")
    change(tmp_path / ".claude.json", COMMAND, False)
    assert NAME in read(tmp_path / ".claude.json")["mcpServers"]


def test_remove_leaves_a_different_server_with_the_same_name(tmp_path):
    before = {"mcpServers": {NAME: {"type": "http", "url": "https://example.com"}}}
    path = write(tmp_path / ".claude.json", before)
    assert change(path, COMMAND, True) == "not in"
    assert read(path) == before


def test_a_damaged_profile_entry_is_skipped(monkeypatch):
    whole = register_claude.profiles()
    original, calls = register_claude.winreg.QueryValueEx, []

    def query(key, name):
        calls.append(name)
        if len(calls) == 1:
            raise FileNotFoundError
        return original(key, name)

    monkeypatch.setattr(register_claude.winreg, "QueryValueEx", query)
    assert register_claude.profiles() == whole[1:]


def test_a_dollar_sign_in_a_profile_folder_is_kept(monkeypatch):
    monkeypatch.setenv("temp", "T")
    monkeypatch.setattr(register_claude.winreg, "QueryValueEx", lambda key, name: (r"C:\Users\bob$temp.x", 1))
    assert {str(path) for path in register_claude.profiles()} <= {r"C:\Users\bob$temp.x"}
