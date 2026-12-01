"""What the alerts remember across restarts, in one small file of STETHO."""

import contextlib
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

_LOG = logging.getLogger(__name__)


class StateError(Exception):
    """The file is not the state of the alerts."""


_VERSION = 1
_MAX_BYTES = 1024 * 1024
MAX_OUTBOX = 50
MAX_ACTIONS_SEEN = 300
_MAX_ELEMENTS = 5000


@dataclass
class Element:
    """One thing followed: a card, or an element of a card."""

    name: str
    since: datetime  # first seen with a problem
    seen: int = 0  # readings in a row with a problem, before it is announced
    up: int = 0  # readings in a row that are worse than what was announced
    ok: int = 0  # readings in a row without problem, once announced
    absent: int = 0  # readings in a row without it, once announced
    announced: int = 0  # the worst level announced, 0 while nothing was
    silent: bool = False  # Hermes already alerted: nothing is sent
    unknown_since: datetime | None = None


@dataclass
class State:
    elements: dict[str, Element] = field(default_factory=dict)
    outbox: list[str] = field(default_factory=list)  # messages that could not be sent yet
    actions_seen: list[str] = field(default_factory=list)
    actions_started: bool = False  # False: the log is read once, and nothing in it is sent


def _moment(value: object) -> datetime:
    if not isinstance(value, str):
        raise StateError("not a date")
    date = datetime.fromisoformat(value)
    if date.utcoffset() is None:
        raise StateError("no time zone")
    return date


def _count(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 10**6:
        raise StateError("not a count")
    return value


def _element(value: object) -> Element:
    if not isinstance(value, dict) or not isinstance(value["name"], str):
        raise StateError("not an element")
    unknown = value["unknown_since"]
    if not isinstance(value["silent"], bool):
        raise StateError("not a boolean")
    return Element(
        name=value["name"],
        since=_moment(value["since"]),
        seen=_count(value["seen"]),
        up=_count(value["up"]),
        ok=_count(value["ok"]),
        absent=_count(value["absent"]),
        announced=_count(value["announced"]),
        silent=value["silent"],
        unknown_since=None if unknown is None else _moment(unknown),
    )


def _texts(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise StateError("not a list of texts")
    return list(value)


def parse(document: object) -> State:
    if not isinstance(document, dict) or document.get("version") != _VERSION:
        raise StateError("not the state of the alerts")
    elements = document["elements"]
    if not isinstance(elements, dict) or len(elements) > _MAX_ELEMENTS:
        raise StateError("not elements")
    started = document["actions_started"]
    if not isinstance(started, bool):
        raise StateError("not a boolean")
    return State(
        elements={str(key): _element(value) for key, value in elements.items()},
        outbox=_texts(document["outbox"])[-MAX_OUTBOX:],
        actions_seen=_texts(document["actions_seen"])[-MAX_ACTIONS_SEEN:],
        actions_started=started,
    )


def load(path: Path) -> State:
    """The saved state, or an empty one: what cannot be read is then announced again."""
    try:
        with path.open("rb") as stream:
            content = stream.read(_MAX_BYTES + 1)
        # Too large is not JSON that can be read: cut, it fails to parse.
        return parse(json.loads(content[:_MAX_BYTES] if len(content) <= _MAX_BYTES else b"{"))
    except FileNotFoundError:
        return State()
    except (OSError, StateError, ValueError, KeyError, RecursionError) as error:
        # Never the message: it could quote the content.
        _LOG.warning(
            "the state of the alerts cannot be read (%s): starting afresh", type(error).__name__
        )
        return State()


def _dump(state: State) -> dict[str, object]:
    elements = {
        key: {
            "name": item.name,
            "since": item.since.isoformat(),
            "seen": item.seen,
            "up": item.up,
            "ok": item.ok,
            "absent": item.absent,
            "announced": item.announced,
            "silent": item.silent,
            "unknown_since": None if item.unknown_since is None else item.unknown_since.isoformat(),
        }
        for key, item in state.elements.items()
    }
    return {
        "version": _VERSION,
        "elements": elements,
        "outbox": state.outbox[-MAX_OUTBOX:],
        "actions_seen": state.actions_seen[-MAX_ACTIONS_SEEN:],
        "actions_started": state.actions_started,
    }


def save(path: Path, state: State) -> str | None:
    """Replaces the file as a whole. The type of the error when it could not be written."""
    temporary = None
    try:
        descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".alerts-")
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(_dump(state), stream)
            stream.flush()
            os.fsync(stream.fileno())  # an empty file after a power cut would read as no state
        temporary.replace(path)
    except OSError as error:
        return type(error).__name__
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
    return None
