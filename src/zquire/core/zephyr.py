import os
import re
from pathlib import Path

from zquire.adapters.west import config_value
from zquire.core.topology import is_zephyr_tree
from zquire.core.workspace import Workspace


def zephyr_base(workspace: Workspace) -> Path | None:
    """The Zephyr tree west would use, in west's order."""
    configured = config_value(workspace.root, "zephyr.base")
    if configured is not None:
        base = workspace.resolve(configured[0])
    elif os.environ.get("ZEPHYR_BASE"):
        base = Path(os.environ["ZEPHYR_BASE"]).resolve()
    else:
        base = _manifest_zephyr(workspace)
    return base if base is not None and is_zephyr_tree(base) else None


def _manifest_zephyr(workspace: Workspace) -> Path | None:
    manifest = workspace.manifest
    if manifest.projects is None:
        return None
    if is_zephyr_tree(manifest.repository):
        return manifest.repository
    return manifest.projects.get("zephyr")


def zephyr_version(base: Path) -> str:
    fields = dict(re.findall(r"^(\w+)\s*=\s*(\S*)", (base / "VERSION").read_text(), re.M))
    version = f"{fields['VERSION_MAJOR']}.{fields['VERSION_MINOR']}.{fields['PATCHLEVEL']}"
    extra = fields.get("EXTRAVERSION")
    return f"{version}-{extra}" if extra else version
