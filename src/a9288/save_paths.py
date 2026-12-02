"""FAT directory components and game-named device save paths."""

import hashlib
from pathlib import Path, PureWindowsPath

SAVE_ROOT = "A:\\系统\\数据\\游戏"
MAX_COMPONENT_BYTES = 60
INVALID_COMPONENT_CHARS = set('<>:"/\\|?*')


def device_directory_component(original: str, *, windows_compatible: bool = False) -> str:
    """Sanitize a FAT component and qualify any replaced or truncated name."""
    safe = "".join("_" if ord(c) < 32 or c in INVALID_COMPONENT_CHARS else c for c in original)
    safe = safe.strip().rstrip(". ")
    safe = safe.encode("gbk", errors="replace").decode("gbk").replace("?", "_")
    safe = safe or "GAM"
    if windows_compatible and PureWindowsPath(safe).is_reserved():
        safe = "_" + safe
    changed = safe != original or len(safe.encode("gbk")) > MAX_COMPONENT_BYTES
    if changed:
        suffix = "_" + hashlib.sha256(original.encode("utf-8")).hexdigest()[:8].upper()
        budget = MAX_COMPONENT_BYTES - len(suffix)
        prefix = ""
        for char in safe:
            if len((prefix + char).encode("gbk")) > budget:
                break
            prefix += char
        safe = prefix.rstrip(". ") + suffix
    return safe


def game_save_name(game: Path) -> str:
    """Keep save identity tied to the source GAM stem."""
    return device_directory_component(game.stem)


def game_save_directory(game: Path) -> str:
    return SAVE_ROOT + "\\" + game_save_name(game)


def c_save_config(game: Path) -> str:
    values = {
        "C6502_SAVE_PARENT_SYSTEM": "A:\\系统",
        "C6502_SAVE_PARENT_DATA": "A:\\系统\\数据",
        "C6502_SAVE_PARENT_GAMES": SAVE_ROOT,
        "C6502_SAVE_DIRECTORY": game_save_directory(game),
    }
    return "".join(
        "#define " + name + ' "' + "".join(f"\\x{b:02x}" for b in path.encode("gbk")) + '"\n'
        for name, path in values.items()
    )
