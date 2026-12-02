"""Keep diptychs at or below half of the regular rotation."""

from typing import Any

HISTORY_KEY = "rotation_layouts"
WINDOW = 12


def pairing_allowed(state: dict[str, Any], slot: int, mode: str) -> bool:
    if mode != "rotation":
        return False
    layouts = state.get(HISTORY_KEY, [])
    if layouts and layouts[-1]["slot"] == slot:
        return layouts[-1]["paired"]
    if state.get("published_slot") == slot and state.get("published_mode") == "rotation":
        # Retain the layout on a rescan or a manual crop change in this slot.
        return state.get("published_layout") == "diptych"
    history = [item for item in layouts if item["slot"] < slot][-(WINDOW - 1) :]
    pairs = sum(item["paired"] for item in history)
    return 2 * (pairs + 1) <= len(history) + 1


def record_rotation_layout(state: dict[str, Any], slot: int, mode: str) -> None:
    if mode != "rotation":
        return
    history = state.get(HISTORY_KEY, [])
    entry = {"slot": slot, "paired": state.get("published_layout") == "diptych"}
    if history and history[-1] == entry:
        return
    history = [item for item in history if item["slot"] < slot]
    state[HISTORY_KEY] = (history + [entry])[-WINDOW:]
