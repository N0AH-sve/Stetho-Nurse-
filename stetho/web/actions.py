"""The routes of the actions. STETHO only leaves requests: NURSE checks and runs them."""

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from stetho import exchange
from stetho.config import Config
from stetho.i18n import Translator
from stetho.patterns import ACTION_CODE, ACTION_TARGET, PRESCRIPTION_ID, REQUESTER
from stetho.web.guard import error_response

_LOG = logging.getLogger(__name__)
CSRF_HEADER = "x-csrf-token"
TOKEN_LIFETIME = timedelta(hours=12)
MAX_TOKEN_LENGTH = 256
MAX_BODY_BYTES = 4096
SHARED_REQUESTER = "shared"
# A little more than the longest action a catalogue allows: 1 h to run and 1 h to verify.
QUEUED_SECONDS = 2 * 60 * 60 + 10 * 60
MAX_QUEUED = 1000
# What a browser reports for a request of the page itself, or typed by a person.
_SAME_ORIGIN = ("same-origin", "none")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _monotonic() -> float:
    return time.monotonic()


class CsrfTokens:
    """Signed with a key made at startup: a token ends when STETHO restarts."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._key = secrets.token_bytes(32)
        self._clock = clock

    def _signature(self, expiry: str) -> str:
        return hmac.new(self._key, expiry.encode(), hashlib.sha256).hexdigest()

    def issue(self) -> tuple[str, datetime]:
        expiry = int((self._clock() + TOKEN_LIFETIME).timestamp())
        token = f"{expiry}.{self._signature(str(expiry))}"
        return token, datetime.fromtimestamp(expiry, UTC)

    def accepts(self, token: str) -> bool:
        if len(token) > MAX_TOKEN_LENGTH or not token.isascii():
            return False
        expiry, _, signature = token.partition(".")
        if not hmac.compare_digest(signature, self._signature(expiry)):
            return False
        # The signature proves that STETHO wrote this number.
        return self._clock().timestamp() < int(expiry)


class Queued:
    """The requests left for NURSE by this STETHO, kept in memory only.

    NURSE removes a request when it starts the action, and writes the result when it ends:
    between the two, only this memory tells that the request exists.
    """

    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._added: dict[str, float] = {}
        self._lock = threading.Lock()

    def _forget_old(self) -> None:
        now = self._monotonic()
        self._added = {k: at for k, at in self._added.items() if now - at < QUEUED_SECONDS}

    def add(self, rx_id: str, answered: Callable[[str], bool]) -> bool:
        """False when too many requests still wait for an answer."""
        with self._lock:
            self._forget_old()
            if len(self._added) >= MAX_QUEUED:
                self._added = {k: at for k, at in self._added.items() if not answered(k)}
            if len(self._added) >= MAX_QUEUED:
                return False
            self._added[rx_id] = self._monotonic()
            return True

    def remove(self, rx_id: str) -> None:
        with self._lock:
            self._added.pop(rx_id, None)

    def holds(self, rx_id: str) -> bool:
        with self._lock:
            self._forget_old()
            return rx_id in self._added


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("repeated key")
    return document


def parse_request(body: bytes) -> tuple[str, str | None] | None:
    """The action and its target, or `None` for anything that is not a `PrescriptionRequest`."""
    try:
        document = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict) or not {"action"} <= set(document) <= {"action", "target"}:
        return None
    action, target = document["action"], document.get("target")
    if not isinstance(action, str) or not ACTION_CODE.fullmatch(action):
        return None
    if target is not None and not (isinstance(target, str) and ACTION_TARGET.fullmatch(target)):
        return None
    return action, target


def _same_origin(request: Request) -> bool:
    # A browser that says nothing is left to the CSRF token.
    values = request.headers.getlist("sec-fetch-site")
    return not values or (len(values) == 1 and values[0] in _SAME_ORIGIN)


def _is_json(request: Request) -> bool:
    values = request.headers.getlist("content-type")
    return len(values) == 1 and values[0].partition(";")[0].strip().lower() == "application/json"


async def _body(request: Request) -> bytes | None:
    """`None` above the limit: nothing more is then read."""
    content = bytearray()
    async for chunk in request.stream():
        content += chunk
        if len(content) > MAX_BODY_BYTES:
            return None
    return bytes(content)


class ActionRoutes:
    def __init__(
        self,
        config: Config,
        translator: Translator,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._results = config.paths.results_dir
        self._prescriptions = config.paths.prescriptions_dir
        self._header = config.auth.requester_header
        self._translator = translator
        self._clock = clock or _utc_now
        self._tokens = CsrfTokens(self._clock)
        self._queued = Queued(monotonic or _monotonic)

    def _error(self, status: int, code: str) -> JSONResponse:
        return error_response(self._translator, status, code)

    def _unavailable(self) -> JSONResponse:
        return self._error(503, "actions_unavailable")

    async def csrf_token(self, _request: Request) -> Response:
        token, expires_at = self._tokens.issue()
        return JSONResponse({"token": token, "expires_at": expires_at.isoformat()})

    def _requester(self, request: Request) -> str | None:
        """Without a configured header, every action has the same requester."""
        if not self._header:
            return SHARED_REQUESTER
        values = [v for k, v in request.scope["headers"] if k.lower() == self._header.encode()]
        if len(values) != 1:
            return None
        try:
            name = values[0].decode("utf-8")
        except UnicodeDecodeError:
            return None
        return name if name.strip() and REQUESTER.fullmatch(name) else None

    async def create(self, request: Request) -> Response:  # noqa: PLR0911  # one per refusal
        if not _same_origin(request):
            return self._error(403, "cross_site")
        tokens = request.headers.getlist(CSRF_HEADER)
        if len(tokens) != 1 or not self._tokens.accepts(tokens[0]):
            return self._error(403, "csrf_invalid")
        requester = self._requester(request)
        if requester is None:
            return self._error(403, "requester_unknown")
        if not _is_json(request):
            return self._error(415, "unsupported_media_type")
        try:
            body = await _body(request)
        except ClientDisconnect:  # nobody reads the answer, and it is no error of STETHO
            return self._error(400, "invalid_request")
        if body is None:
            return self._error(413, "payload_too_large")
        asked = parse_request(body)
        if asked is None:
            return self._error(400, "invalid_request")
        return await run_in_threadpool(self._leave, asked[0], asked[1], requester)

    def _answered(self, rx_id: str) -> bool:
        return (self._results / f"{rx_id}.json").exists()

    def _leave(self, action: str, target: str | None, requester: str) -> Response:
        now = self._clock()
        if exchange.read_catalogue(self._results, now) is None:
            return self._unavailable()
        rx_id = exchange.new_identifier()
        prescription = {
            "rx_id": rx_id,
            "action": action,
            "target": target,
            "origin": "manual",
            "requested_by": requester,
            "created_at": now.isoformat(),
        }
        try:
            # Known before NURSE can see it.
            if not self._queued.add(rx_id, self._answered):
                _LOG.warning("too many requests wait for an answer: no more is accepted")
                return self._unavailable()
            exchange.write_prescription(self._prescriptions, prescription)
        except OSError as error:
            self._queued.remove(rx_id)
            # The message could hold a path of the installation.
            _LOG.error("a request cannot be written: %s", type(error).__name__)
            return self._unavailable()
        _LOG.info("request %s left for NURSE: %s", rx_id, action)
        return JSONResponse({"rx_id": rx_id, "status": "queued"}, status_code=202)

    async def result(self, request: Request) -> Response:
        rx_id = request.path_params["rx_id"]
        if not PRESCRIPTION_ID.fullmatch(rx_id):
            return self._error(404, "not_found")
        return await run_in_threadpool(self._follow, rx_id)

    def _follow(self, rx_id: str) -> Response:
        # Asked first: an answer written meanwhile must not give "not found".
        waiting = self._queued.holds(rx_id)
        try:
            found = exchange.read_result(self._results, rx_id)
        except (exchange.UnreadableError, OSError):
            return self._unavailable()
        if found is not None:
            # Answered: should NURSE remove the result, it must not look queued again.
            self._queued.remove(rx_id)
            return JSONResponse(found)
        if not waiting:
            return self._error(404, "not_found")
        empty = dict.fromkeys(
            (
                "refusal_reason",
                "exit_code",
                "output_excerpt",
                "anomaly",
                "started_at",
                "finished_at",
                "verified",
            )
        )
        return JSONResponse({"rx_id": rx_id, "status": "queued", **empty})

    async def log(self, _request: Request) -> Response:
        try:
            entries = await run_in_threadpool(exchange.read_log, self._results)
        except (exchange.UnreadableError, OSError):
            return self._unavailable()
        return JSONResponse(entries)
