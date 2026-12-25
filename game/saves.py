import re
from pathlib import Path

from game import config
from game.memory import saved_campaign


def campaigns_dir() -> Path:
    return config.data_dir() / "campaigns"


def slot_path(slot: str) -> Path:
    return campaigns_dir() / (re.sub(r'[ /\-<>:"\\|?*]', "_", slot.strip().lower()) + ".sqlite3")


def unused_slot(name: str) -> str:
    base = name.encode()[:150].decode(errors="ignore").strip() or "adventurer"
    slot, number = base, 2
    while slot_path(slot).exists():
        slot, number = f"{base} {number}", number + 1
    return slot


def list_saves() -> list[dict]:
    saves = []
    for path in campaigns_dir().glob("*.sqlite3"):
        try:
            meta, state = saved_campaign(path)
        except Exception:
            continue
        copy = "" if path == slot_path(meta["player_name"]) else path.stem.replace("_", " ")
        saves.append({"slot": path.stem, "name": meta["player_name"] or path.stem, "copy": copy, "location": state["location"],
                      "turn": meta["current_turn"], "saved_at": meta["updated_at"]})
    return sorted(saves, key=lambda save: save["saved_at"], reverse=True)


def delete_save(slot: str) -> None:
    path = slot_path(slot)
    for file in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        file.unlink(missing_ok=True)
