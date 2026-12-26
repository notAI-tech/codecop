"""Local verification records."""
import tomllib
from importlib.metadata import version
from pathlib import Path

_project = Path(__file__).resolve().parents[2] / "pyproject.toml"
__version__ = (tomllib.loads(_project.read_text())["project"]["version"]
               if _project.is_file() else version("codecop"))
