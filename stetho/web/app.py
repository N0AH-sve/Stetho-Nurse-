"""The application: its routes, the probe that runs beside them and the protections."""

import contextlib
import logging
import threading
from collections.abc import AsyncIterator

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from stetho.alerts.runner import AlertRunner
from stetho.config import Config
from stetho.errors import summarise_error
from stetho.i18n import Translator
from stetho.probe import Probe, ProbeReport
from stetho.web.guard import Guard, error_response
from stetho.web.report import ReportStore
from stetho.web.routes import build_routes

_LOG = logging.getLogger(__name__)
# A stuck sensor must not hold the stop of STETHO, whatever its time limit.
_MAX_STOP_WAIT_SECONDS: float = 5


def create_app(
    config: Config,
    translator: Translator,
    probe: Probe,
    store: ReportStore,
    alerts: AlertRunner | None = None,
) -> ASGIApp:
    """The protected application. The probe, and the alerts if any, run from startup to shutdown."""

    def publish(report: ProbeReport) -> None:
        store.publish(report)
        if alerts is not None:
            alerts.notify(report)

    @contextlib.asynccontextmanager
    async def probing(_app: Starlette) -> AsyncIterator[None]:
        stop = threading.Event()
        thread = threading.Thread(
            target=probe.run_forever,
            args=(config.probe.interval_seconds, stop, publish),
            name="probe",
            daemon=True,
        )
        thread.start()
        alerting = None
        if alerts is not None:
            alerting = threading.Thread(
                target=alerts.run_forever, args=(stop,), name="alerts", daemon=True
            )
            alerting.start()
        _LOG.info(
            "STETHO has started: a reading every %s s, at most %s s for each sensor",
            config.probe.interval_seconds,
            config.probe.sensor_timeout_seconds,
        )
        try:
            yield
        finally:
            stop.set()
            wait = min(config.probe.sensor_timeout_seconds + 1, _MAX_STOP_WAIT_SECONDS)
            await run_in_threadpool(thread.join, wait)
            if alerting is not None:
                # A message that is being sent is not waited for: it would be sent again.
                await run_in_threadpool(alerting.join, 1)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            async with probing(app):
                yield
        except Exception as error:
            # Written here: the web server only passes on a text, which is not shown.
            store.failed = True
            summary = summarise_error(error)
            calls = "".join(f"\n  {call}" for call in summary.calls)
            _LOG.error("startup or shutdown failed: %s%s", summary.error_type, calls)
            raise

    async def http_error(_request: Request, error: Exception) -> Response:
        assert isinstance(error, HTTPException)  # noqa: S101 - registered for it only
        # The guard already refuses the methods. A 405 of the router means a path that only
        # looks like a route, such as one that ends with a newline: it does not exist.
        status = 404 if error.status_code == 405 else error.status_code  # noqa: PLR2004
        code = "not_found" if status == 404 else "internal_error"  # noqa: PLR2004
        return error_response(translator, status, code)

    async def unexpected_error(_request: Request, _error: Exception) -> Response:
        return error_response(translator, 500, "internal_error")

    app = Starlette(
        routes=build_routes(config, translator, store),
        exception_handlers={HTTPException: http_error, Exception: unexpected_error},
        lifespan=lifespan,
    )
    # A redirection would be an address built from the request.
    app.router.redirect_slashes = False
    return Guard(
        app,
        allowed_hosts=config.server.allowed_hosts,
        password=config.auth.password,
        translator=translator,
    )
