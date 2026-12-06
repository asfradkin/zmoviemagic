"""Recognize Disney+ player evidence from fresh XML; never operate the device."""
from dataclasses import dataclass
import re
from xml.etree import ElementTree


@dataclass(frozen=True)
class PlayerScreen:
    state: str
    title: str
    controls_hidden: bool
    restart_focused: bool
    position_seconds: int | None


def read_player(xml, package="com.disney.disneyplus"):
    """Return conservative player evidence, or None for unknown/ambiguous UI."""
    if (not isinstance(xml, str) or len(xml.encode("utf-8")) > 65536
            or "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper()):
        return None
    try:
        root = ElementTree.fromstring(xml)
    except (ElementTree.ParseError, ValueError):
        return None
    nodes = list(root.iter("node"))
    if root.tag != "hierarchy" or not nodes or any(n.get("package") != package for n in nodes):
        return None

    def matches(name):
        return [n for n in nodes if n.get("resource-id") == package + ":id/" + name]

    players, videos, views = matches("playbackRoot"), matches("videoView"), matches("playback_view")
    if any(len(group) != 1 for group in (players, videos, views)):
        return None
    # Reject dialogs/sibling content, including same-package overlays outside the player.
    parents = {child: parent for parent in root.iter() for child in parent}
    allowed = set(players[0].iter())
    ancestor = players[0]
    while ancestor in parents:
        ancestor = parents[ancestor]
        allowed.add(ancestor)
    if any(n not in allowed or n.get("enabled") != "true" for n in (players[0], videos[0], views[0])):
        return None
    if any(n not in allowed for n in nodes):
        return None
    state = videos[0].get("content-desc")
    if state not in ("playing", "paused"):
        return None
    titles, buttons, times = matches("topBarTitle"), matches("restartButton"), matches("currentTimeTextView")
    if any(len(group) > 1 for group in (titles, buttons, times)):
        return None
    focused = [n for n in nodes if n.get("focused") == "true"]
    restart_focused = (len(buttons) == 1 and focused == buttons
                       and buttons[0].get("content-desc") == "Restart"
                       and all(buttons[0].get(flag) == "true"
                               for flag in ("enabled", "clickable", "focusable")))
    hidden = (not titles and not buttons and not matches("bottomBar")
              and not matches("controlsContainer") and focused == views)
    position = None
    if times:
        value = times[0].get("text", "")
        if re.fullmatch(r"(?:[0-9]{1,2}:)?[0-9]{1,2}:[0-5][0-9]", value):
            parts = [int(part) for part in value.split(":")]
            if len(parts) == 2 or parts[1] < 60:
                position = 0
                for part in parts:
                    position = position * 60 + part
    return PlayerScreen(state, titles[0].get("text", "").strip() if titles else "",
                        hidden, restart_focused, position)
