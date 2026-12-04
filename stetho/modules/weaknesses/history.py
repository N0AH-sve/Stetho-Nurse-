"""The sizes of the last 7 days, one point per hour, kept in a file of STETHO.

Only item identifiers, dates and numbers are written. The file is replaced as a whole; one that
cannot be read is started afresh, since the history only helps to read the sizes.
"""

import contextlib
import json
import logging
import os
import tempfile
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from stetho.results import Point

FILE_NAME = "weaknesses-history.json"
KEEP = timedelta(days=7)
STEP = timedelta(hours=1)
_VERSION = 1
_MAX_ITEMS = 1000
_MAX_POINTS = 7 * 24 + 1
_MAX_BYTES = 8 * 1024 * 1024
_LOG = logging.getLogger(__name__)


def _points(value: object) -> list[Point]:
    if not isinstance(value, list):
        raise TypeError
    points = []
    for entry in value[-_MAX_POINTS:]:
        if not isinstance(entry, list) or len(entry) != 2:  # noqa: PLR2004  # date and value
            raise TypeError
        moment, size = entry
        if not isinstance(moment, str) or not isinstance(size, int) or isinstance(size, bool):
            raise TypeError
        points.append(Point(datetime.fromisoformat(moment), size))
    # Written by STETHO in order, but the order is what `record` relies on.
    return sorted(points, key=lambda point: point.at)


def _parse(document: object) -> dict[str, list[Point]]:
    if not isinstance(document, dict) or document.get("version") != _VERSION:
        raise ValueError
    items = document.get("items")
    if not isinstance(items, dict) or len(items) > _MAX_ITEMS:
        raise ValueError
    return {str(key): _points(value) for key, value in items.items()}


class History:
    """Not thread-safe: the sensor reads one at a time."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._items = self._load()

    def _load(self) -> dict[str, list[Point]]:
        try:
            with self._path.open("rb") as stream:
                content = stream.read(_MAX_BYTES + 1)
            # Too large is not JSON that can be read: cut, it fails to parse.
            return _parse(json.loads(content if len(content) <= _MAX_BYTES else b"{"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, RecursionError) as error:
            # Never the message: it could quote the content.
            _LOG.warning(
                "the history of the weaknesses cannot be read (%s): starting afresh",
                type(error).__name__,
            )
            return {}

    def record(
        self, sizes: Mapping[str, int], now: datetime, current: Iterable[str] = ()
    ) -> Mapping[str, tuple[Point, ...]]:
        """Add the sizes measured now, at most one point per hour, and give the history of each
        current item, measured now or not: a measure cut short keeps its past points."""
        wanted = set(sizes) | set(current)
        changed = False
        for key, size in sizes.items():
            points = [point for point in self._items.get(key, []) if now - KEEP <= point.at <= now]
            if not points or now - points[-1].at >= STEP:
                points.append(Point(now, size))
                changed = True
            self._items[key] = points
        # The items no longer measured are forgotten when their last point is too old.
        for key in list(self._items):
            if key not in wanted and not any(now - point.at <= KEEP for point in self._items[key]):
                del self._items[key]
                changed = True
        if len(self._items) > _MAX_ITEMS:
            for key in sorted(self._items, key=lambda name: name not in wanted)[_MAX_ITEMS:]:
                del self._items[key]
        if changed:
            self._save()
        return {
            key: tuple(point for point in points if now - KEEP <= point.at <= now)
            for key, points in self._items.items()
            if key in wanted
        }

    def _save(self) -> None:
        document = {
            "version": _VERSION,
            "items": {
                key: [[point.at.isoformat(), point.value] for point in points]
                for key, points in self._items.items()
            },
        }
        temporary = None
        try:
            descriptor, name = tempfile.mkstemp(dir=self._path.parent, prefix=".weaknesses-")
            temporary = Path(name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(document, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self._path)
        except OSError as error:
            _LOG.warning("the history of the weaknesses cannot be saved (%s)", type(error).__name__)
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()
