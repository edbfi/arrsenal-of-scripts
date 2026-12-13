"""Compose stack ordering shared by planned and emergency operations."""

from pathlib import Path


def discover(stacks: Path) -> list[Path]:
    """Look in the root and one level below it, deferring autoheal until last."""
    files: list[Path] = []
    for path in stacks.iterdir():
        if path.is_dir() and not path.is_symlink():
            files.extend(
                child
                for child in path.iterdir()
                if child.name in ("compose.yaml", "compose.yml") and child.is_file()
            )
        elif path.name in ("compose.yaml", "compose.yml") and path.is_file():
            files.append(path)
    return sorted(files, key=lambda p: (p.parent.name == "010-autoheal", p))
