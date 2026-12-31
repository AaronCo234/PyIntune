import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent


def pins(name):
    found = re.findall(r"^([\w.-]+)==([^\s\\]+)", (ROOT / name).read_text(encoding="utf-8"), re.MULTILINE)
    return {package.lower().replace("_", "-"): version for package, version in found}


def test_the_installer_uses_the_tested_versions():
    required, tested = pins("requirements.txt"), pins("constraints.txt")
    assert required.items() <= tested.items()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert {re.match(r"[\w-]+", entry)[0] for entry in project["dependencies"]} <= required.keys()
