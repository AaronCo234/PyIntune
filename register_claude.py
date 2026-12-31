"""Add this server to Claude Code and Claude Desktop for every user of this PC, or take it out again with --remove."""

import argparse
import json
import os
import sys
import tempfile
import winreg
from pathlib import Path

NAME = "intune-readonly"
ARGUMENTS = ["-I", "-m", "intune_readonly_mcp"]
DESKTOP_FILE = "claude_desktop_config.json"
ATTEMPTS = 3
PROFILES = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"
PEOPLE = ("S-1-5-21-", "S-1-12-1-")


def profiles() -> list[Path]:
    """The profile folder of every person who has used this PC."""
    found = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, PROFILES) as key:
        for index in range(winreg.QueryInfoKey(key)[0]):
            sid = winreg.EnumKey(key, index)
            if not sid.startswith(PEOPLE):
                continue
            try:
                with winreg.OpenKey(key, sid) as person:
                    folder = winreg.QueryValueEx(person, "ProfileImagePath")[0]
            except FileNotFoundError:
                continue
            found.append(Path(winreg.ExpandEnvironmentStrings(folder)))
    return found


def config_files(profile: Path) -> list[Path]:
    """The settings files of the Claude apps this person has."""
    roaming, local = profile / "AppData" / "Roaming", profile / "AppData" / "Local"
    files = []
    if os.path.exists(profile / ".claude.json") or os.path.isdir(profile / ".claude"):
        files.append(profile / ".claude.json")
    desktop = [
        roaming / "Claude",
        roaming / "Claude-3p",
        local / "Claude-3p",
        *(folder / "LocalCache" / "Roaming" / "Claude" for folder in (local / "Packages").glob("Claude_*")),
        *(local / "Claude-Data").glob("claude_*"),
    ]
    return files + [folder / DESKTOP_FILE for folder in desktop if os.path.isdir(folder)]


def leads_elsewhere(profile: Path, path: Path) -> bool:
    expected = os.path.join(os.path.realpath(profile), os.path.relpath(path, profile))
    return os.path.normcase(os.path.realpath(path)) != os.path.normcase(expected)


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def edit(content: bytes | None, kind: dict, command: str, remove: bool) -> tuple[bytes | None, str]:
    """The new content, or None if nothing has to change, and what was done. Everything else in the file is kept."""
    text = (content or b"").decode("utf-8-sig")
    settings = json.loads(text) if text.strip() else {}
    if not isinstance(settings, dict) or not isinstance(settings.get("mcpServers", {}), dict):
        raise ValueError("it does not have the expected layout")
    servers = settings.setdefault("mcpServers", {})
    current = servers.get(NAME)
    foreign = current is not None and (not isinstance(current, dict) or "url" in current)
    if remove:
        if NAME not in servers or foreign:
            return None, "not in"
        del servers[NAME]
    else:
        if foreign:
            raise ValueError(f"it has a different server named {NAME}")
        entry = kind | (current or {}) | {"command": command, "args": ARGUMENTS}
        if entry == current:
            return None, "already in"
        servers[NAME] = entry
    try:
        new = json.dumps(settings, indent=2, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        new = json.dumps(settings, indent=2).encode("utf-8")
    return new, "removed from" if remove else "updated in" if current else "added to"


def change(path: Path, command: str, remove: bool) -> str:
    """Add, update or remove the server in one settings file, without losing what an app saves at the same moment."""
    kind = {"type": "stdio"} if path.name == ".claude.json" else {}
    for _ in range(ATTEMPTS):
        before = read_bytes(path)
        new, result = edit(before, kind, command, remove)
        if new is None:
            return result
        handle, name = tempfile.mkstemp(".tmp", f"{path.name}.{NAME}.", path.parent)
        temporary = Path(name)
        try:
            with open(handle, "wb") as file:
                file.write(new)
            if read_bytes(path) == before:
                os.replace(temporary, path)
                return result
        finally:
            temporary.unlink(missing_ok=True)
    raise ValueError("another program keeps changing it; close Claude and try again")


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remove", action="store_true", help="take the server out")
    options = parser.parse_args(arguments)
    sys.stdout.reconfigure(errors="backslashreplace")

    files = {}
    for profile in profiles():
        files |= {os.path.normcase(path): (profile, path) for path in config_files(profile)}
    own = os.environ.get("CLAUDE_CONFIG_DIR")
    if own and os.path.isabs(own) and os.path.isdir(own):
        files.setdefault(os.path.normcase(Path(own) / ".claude.json"), (Path(own), Path(own) / ".claude.json"))

    failed = False
    for base, path in files.values():
        try:
            if leads_elsewhere(base, path):
                raise ValueError("it is a link to another place")
            print(f"{NAME} {change(path, sys.executable, options.remove)} {path}")
        except (OSError, ValueError, RecursionError, MemoryError) as error:
            failed = True
            print(f"{path} was not changed: {error}")
    if not files:
        print("No Claude Code or Claude Desktop settings were found for any user.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
