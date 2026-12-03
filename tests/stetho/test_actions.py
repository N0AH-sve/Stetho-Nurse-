"""The routes of the actions: the protections, the request left for NURSE and what it answers."""

import base64
import json
import logging
import os
import stat
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from openapi_schema_validator import OAS31Validator, oas31_format_checker

from nurse import reception as nurse_reception
from nurse import records
from nurse.execution import Outcome
from nurse.runner import Runner
from nurse.settings import load_catalogue, load_settings
from stetho import exchange, patterns
from stetho.config import parse_config
from stetho.i18n import load_translator
from stetho.probe import Probe
from stetho.web import actions
from stetho.web.app import create_app
from stetho.web.report import ReportStore

ROOT = Path(__file__).parents[2]
CONTRACT = yaml.safe_load((ROOT / "stetho" / "openapi.yaml").read_text(encoding="utf-8"))
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
PHRASE = "made-up-password-long-enough"
MARKER = "made-up-private-text"
SUBMIT = "/api/v1/prescriptions"
JOB = "111111111111"
BODY = {"action": "RERUN_JOB", "target": JOB}


def check_schema(name: str, value: object) -> None:
    schema = {"$ref": f"#/components/schemas/{name}", "components": CONTRACT["components"]}
    OAS31Validator(schema, format_checker=oas31_format_checker).validate(value)


class Answer:
    def __init__(self, status: int, headers: dict[bytes, bytes], body: bytes) -> None:
        self.status, self.headers, self.body = status, headers, body

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def outcome(self) -> tuple[int, str]:
        check_schema("Error", self.json)
        return self.status, self.json["code"]


class Site:
    """STETHO with folders and clocks of its own."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header: str = "") -> None:
        self.moment, self.seconds = NOW, 1000.0
        monkeypatch.setattr(actions, "_utc_now", lambda: self.moment)
        monkeypatch.setattr(actions, "_monotonic", lambda: self.seconds)
        self.prescriptions = tmp_path / "prescriptions"
        self.results = tmp_path / "results"
        self.prescriptions.mkdir()
        self.results.mkdir()
        document = yaml.safe_load((ROOT / "config" / "stetho.example.yaml").read_text("utf-8"))
        document["auth"] = {"password": PHRASE, "requester_header": header}
        document["paths"]["prescriptions_dir"] = str(self.prescriptions)
        document["paths"]["results_dir"] = str(self.results)
        document["modules"]["weaknesses"]["enabled"] = False  # it measures this machine
        self.app = self.start(parse_config(document))
        self.config = parse_config(document)
        self.available()

    def start(self, config: Any) -> Any:
        translator = load_translator(config.language)
        probe = Probe((), translator, timeout_seconds=1, clock=lambda: NOW)
        return create_app(config, translator, probe, ReportStore())

    def available(self, **changes: object) -> None:
        summary: dict[str, object] = {
            "written_at": self.moment.isoformat(),
            "actions_allowed": True,
            "restart_allowed_at": None,
            "actions": [],
        }
        (self.results / "_catalogue.json").write_text(json.dumps({**summary, **changes}))

    def call(  # noqa: PLR0913  # the parts of a request
        self,
        method: str,
        path: str,
        headers: Sequence[tuple[str, bytes | str]] = (),
        body: bytes | list[bytes] = b"",
        *,
        query: str = "",
        authenticated: bool = True,
    ) -> Answer:
        sent_headers = [(b"host", b"localhost")]
        if authenticated:
            credentials = base64.b64encode(f"u:{PHRASE}".encode())
            sent_headers.append((b"authorization", b"Basic " + credentials))
        sent_headers += [
            (name.lower().encode(), value if isinstance(value, bytes) else value.encode())
            for name, value in headers
        ]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": query.encode(),
            "headers": sent_headers,
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
        }
        chunks = list(body) if isinstance(body, list) else [body]
        sent: list[Any] = []

        async def receive() -> dict[str, Any]:
            if not chunks:
                return {"type": "http.disconnect"}
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

        async def send(message: Any) -> None:
            sent.append(message)

        anyio.run(self.app, scope, receive, send)
        content = b"".join(message.get("body", b"") for message in sent[1:])
        return Answer(sent[0]["status"], dict(sent[0]["headers"]), content)

    def get(self, path: str, **options: Any) -> Answer:
        return self.call("GET", path, **options)

    def token(self) -> str:
        return str(self.get("/api/v1/csrf-token").json["token"])

    def submit(  # noqa: PLR0913  # the parts of a request
        self,
        body: object = None,
        headers: Sequence[tuple[str, bytes | str]] = (),
        *,
        token: str | None = None,
        kind: str = "application/json",
        query: str = "",
        authenticated: bool = True,
    ) -> Answer:
        content = BODY if body is None else body
        if not isinstance(content, bytes | list):
            content = json.dumps(content).encode()
        usual = [("X-CSRF-Token", self.token() if token is None else token)]
        if kind:
            usual.append(("Content-Type", kind))
        return self.call(
            "POST",
            SUBMIT,
            [*usual, *headers],
            content,
            query=query,
            authenticated=authenticated,
        )

    def written(self) -> list[Path]:
        return list(self.prescriptions.iterdir())


type MakeSite = Callable[..., Site]


@pytest.fixture
def make_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MakeSite:
    return lambda header="": Site(tmp_path, monkeypatch, header)


@pytest.fixture
def site(make_site: MakeSite) -> Site:
    return make_site()


def refused(site: Site, answer: Answer, status: int, code: str) -> None:
    assert answer.outcome == (status, code)
    assert site.written() == []


# --- The request left for NURSE ----------------------------------------------------------------


def test_a_request_is_left_for_nurse(site: Site) -> None:
    answer = site.submit()

    assert answer.status == 202
    check_schema("PrescriptionQueued", answer.json)
    rx_id = answer.json["rx_id"]
    (path,) = site.written()
    assert path.name == f"{rx_id}.json"
    written = json.loads(path.read_bytes())
    check_schema("Prescription", written)
    assert written == {
        "rx_id": rx_id,
        "action": "RERUN_JOB",
        "target": JOB,
        "origin": "manual",
        "requested_by": "shared",
        "created_at": "2026-01-15T12:00:00+00:00",
    }


@pytest.mark.parametrize("mask", [0o022, 0o077, 0o000])
def test_the_request_is_readable_by_the_group_whatever_the_umask(site: Site, mask: int) -> None:
    previous = os.umask(mask)
    try:
        site.submit()
    finally:
        os.umask(previous)

    assert stat.S_IMODE(site.written()[0].stat().st_mode) == 0o640


def test_each_request_has_its_own_identifier(site: Site) -> None:
    identifiers = {site.submit().json["rx_id"] for _ in range(5)}

    assert len(identifiers) == len(site.written()) == 5


@pytest.mark.parametrize("body", [{"action": "UNKNOWN_ONE"}, {"action": "X", "target": None}])
def test_nurse_judges_the_action_and_the_target_may_be_left_out(site: Site, body: object) -> None:
    assert site.submit(body).status == 202


def test_json_with_a_charset_is_accepted(site: Site) -> None:
    assert site.submit(kind="Application/JSON; charset=utf-8").status == 202


def test_a_body_in_pieces_is_read_whole(site: Site) -> None:
    content = json.dumps(BODY).encode()

    assert site.submit([content[:5], content[5:]]).status == 202


# --- Protections -------------------------------------------------------------------------------


def test_the_submission_needs_the_password(site: Site) -> None:
    refused(site, site.submit(authenticated=False), 401, "unauthorized")


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE", "OPTIONS", "PATCH"])
def test_the_submission_accepts_post_only(site: Site, method: str) -> None:
    answer = site.call(method, SUBMIT)

    assert (answer.status, answer.headers[b"allow"]) == (405, b"POST")


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/health",
        "/api/v1/status",
        "/api/v1/actions",
        "/api/v1/csrf-token",
        f"{SUBMIT}/rx-1",
        f"{SUBMIT}/",
    ],
)
def test_post_is_refused_everywhere_else(site: Site, path: str) -> None:
    answer = site.call("POST", path)

    assert (answer.status, answer.headers[b"allow"]) == (405, b"GET, HEAD")


@pytest.mark.parametrize("value", ["cross-site", "same-site", "", "Same-Origin", "other"])
def test_a_request_from_another_origin_is_refused(site: Site, value: str) -> None:
    refused(site, site.submit(headers=[("Sec-Fetch-Site", value)]), 403, "cross_site")


def test_a_repeated_origin_header_is_refused(site: Site) -> None:
    headers = [("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "same-origin")]

    refused(site, site.submit(headers=headers), 403, "cross_site")


@pytest.mark.parametrize("value", ["same-origin", "none"])
def test_a_request_of_the_page_is_accepted(site: Site, value: str) -> None:
    assert site.submit(headers=[("Sec-Fetch-Site", value)]).status == 202


@pytest.mark.parametrize(
    "token", ["", "x", ".", "1.2", "9999999999.abc", "a" * 257, "é", "-1.", "1e9.x"]
)
def test_a_wrong_token_is_refused(site: Site, token: str) -> None:
    answer = site.submit(token=token.encode().decode("latin-1"))

    refused(site, answer, 403, "csrf_invalid")


def test_a_missing_or_repeated_token_is_refused(site: Site) -> None:
    kind = ("Content-Type", "application/json")
    token = ("X-CSRF-Token", site.token())
    content = json.dumps(BODY).encode()

    for headers in ([kind], [kind, token, token]):
        refused(site, site.call("POST", SUBMIT, headers, content), 403, "csrf_invalid")


def test_a_changed_token_is_refused(site: Site) -> None:
    expiry, signature = site.token().split(".")

    for token in (f"{int(expiry) + 1}.{signature}", f"{expiry}.{signature[:-1]}"):
        refused(site, site.submit(token=token), 403, "csrf_invalid")


def test_a_token_lasts_twelve_hours(site: Site) -> None:
    answer = site.get("/api/v1/csrf-token").json
    check_schema("CsrfToken", answer)
    assert answer["expires_at"] == "2026-01-16T00:00:00+00:00"

    site.moment = NOW + timedelta(hours=12, seconds=-1)
    site.available()
    assert site.submit(token=answer["token"]).status == 202
    site.moment = NOW + timedelta(hours=12)
    site.available()
    assert site.submit(token=answer["token"]).outcome == (403, "csrf_invalid")


def test_a_token_ends_when_stetho_restarts(site: Site) -> None:
    token = site.token()
    site.app = site.start(site.config)

    refused(site, site.submit(token=token), 403, "csrf_invalid")


@pytest.mark.parametrize(
    "kind", ["", "text/plain", "application/x-www-form-urlencoded", "application/jsonx"]
)
def test_only_json_is_accepted(site: Site, kind: str) -> None:
    refused(site, site.submit(kind=kind), 415, "unsupported_media_type")


def test_the_size_is_limited(site: Site) -> None:
    content = json.dumps(BODY).encode()
    padded = content + b" " * (4096 - len(content))

    assert site.submit(padded).status == 202
    site.written()[0].unlink()
    refused(site, site.submit(padded + b" "), 413, "payload_too_large")
    refused(site, site.submit([padded, b" ", b"never read"]), 413, "payload_too_large")


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"[]",
        b"null",
        b"{}",
        b"\xff",
        b"[" * 4000,
        b'{"action": "X", "action": "Y"}',
        b'{"action": "X", "reason": "made-up-private-text"}',
        b'{"action": "x"}',
        b'{"action": "X\\n"}',
        b'{"action": 1}',
        b'{"target": "abc"}',
        b'{"action": "X", "target": "--help"}',
        b'{"action": "X", "target": "a/b"}',
        b'{"action": "X", "target": ""}',
        b'{"action": "X", "target": NaN}',
        b'{"action": "X", "target": 1}',
    ],
)
def test_anything_but_a_request_is_refused(site: Site, content: bytes) -> None:
    answer = site.submit(content)

    refused(site, answer, 400, "invalid_request")
    assert MARKER not in answer.body.decode()


def test_the_submission_takes_no_parameter(site: Site) -> None:
    refused(site, site.submit(query="action=X"), 400, "invalid_request")


# --- Who asks ----------------------------------------------------------------------------------


def test_the_requester_comes_from_the_configured_header(make_site: MakeSite) -> None:
    site = make_site("X-Remote-User")

    answer = site.submit(headers=[("X-Remote-User", "équipe".encode())])

    assert answer.status == 202
    assert json.loads(site.written()[0].read_bytes())["requested_by"] == "équipe"


@pytest.mark.parametrize(
    "values",
    [[], [b""], [b"  "], [b"a", b"a"], [b"a" * 65], [b"a\tb"], [b"\xff"], ["\x85".encode()]],
)
def test_a_missing_or_invalid_requester_is_refused(
    make_site: MakeSite, values: list[bytes]
) -> None:
    site = make_site("X-Remote-User")

    answer = site.submit(headers=[("X-Remote-User", value) for value in values])

    refused(site, answer, 403, "requester_unknown")


def test_without_a_configured_header_none_is_read(site: Site) -> None:
    site.submit(headers=[("X-Remote-User", "someone")])

    assert json.loads(site.written()[0].read_bytes())["requested_by"] == "shared"


# --- NURSE absent ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"actions_allowed": False},
        {"actions_allowed": "true"},
        {"actions_allowed": 1},
        {"written_at": None},
        {"written_at": "yesterday"},
        {"written_at": "2026-01-15T12:00:00"},
        {"written_at": "2026-13-15T12:00:00Z"},
        {"written_at": "2026-01-15T11:57:59Z"},
        {"written_at": "2026-01-15T12:01:01Z"},
    ],
)
def test_nothing_is_written_unless_nurse_can_run_actions(
    site: Site, changes: dict[str, object]
) -> None:
    site.available(**changes)

    refused(site, site.submit(), 503, "actions_unavailable")


@pytest.mark.parametrize("written", ["2026-01-15T11:58:00Z", "2026-01-15T12:01:00Z"])
def test_a_summary_at_the_limit_of_its_age_is_accepted(site: Site, written: str) -> None:
    site.available(written_at=written)

    assert site.submit().status == 202


@pytest.mark.parametrize("kind", ["missing", "broken", "list", "large", "link", "folder", "pipe"])
def test_nothing_is_written_without_a_readable_summary(site: Site, kind: str) -> None:
    path = site.results / "_catalogue.json"
    sound = path.read_bytes()
    path.unlink()
    if kind == "broken":
        path.write_bytes(sound[:-1])
    elif kind == "list":
        path.write_text("[]")
    elif kind == "large":
        path.write_bytes(sound + b" " * 256 * 1024)
    elif kind == "link":
        (site.results / "real").write_bytes(sound)
        path.symlink_to(site.results / "real")
    elif kind == "folder":
        path.mkdir()
    elif kind == "pipe":
        os.mkfifo(path)

    refused(site, site.submit(), 503, "actions_unavailable")


def test_a_folder_that_cannot_be_written_answers_unavailable(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    site.prescriptions.rmdir()

    with caplog.at_level(logging.ERROR):
        answer = site.submit()

    assert answer.outcome == (503, "actions_unavailable")
    assert "FileNotFoundError" in caplog.text
    assert str(site.prescriptions) not in caplog.text


@pytest.mark.parametrize("step", ["os.fsync", "pathlib.Path.replace"])
def test_a_request_that_fails_to_be_written_leaves_nothing(
    site: Site, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    def fail(*_: object) -> None:
        raise OSError("made up")

    token = site.token()
    monkeypatch.setattr(step, fail)

    refused(site, site.submit(token=token), 503, "actions_unavailable")


def test_nothing_after_the_writing_can_turn_it_into_a_failure(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise OSError("made up")

    token = site.token()
    monkeypatch.setattr("pathlib.Path.unlink", fail)

    assert site.submit(token=token).status == 202


def test_a_failed_cleanup_does_not_hide_a_failed_writing(
    site: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(*_: object) -> None:
        raise PermissionError("made up")

    def fail(*_: object, **__: object) -> None:
        raise OSError("made up")

    token = site.token()
    monkeypatch.setattr("os.fsync", full)
    monkeypatch.setattr("pathlib.Path.unlink", fail)

    with caplog.at_level(logging.ERROR):
        assert site.submit(token=token).outcome == (503, "actions_unavailable")

    assert "PermissionError" in caplog.text


def test_a_request_that_could_not_be_written_is_not_followed(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exchange, "new_identifier", lambda: "rx-made-up")
    site.prescriptions.rmdir()
    site.submit()

    assert site.get(f"{SUBMIT}/rx-made-up").outcome == (404, "not_found")


def test_a_client_that_leaves_during_the_body_writes_nothing_and_no_error(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    token = site.token()
    with caplog.at_level(logging.ERROR):
        answer = site.submit([], token=token)  # no piece of the body arrives

    refused(site, answer, 400, "invalid_request")
    assert caplog.text == ""


@pytest.mark.parametrize("path", [f"{SUBMIT}\n", "/api/v1/csrf-token/x"])
def test_a_path_that_only_looks_like_a_route_is_not_found(site: Site, path: str) -> None:
    assert site.get(path).outcome == (404, "not_found")


def test_too_many_waiting_requests_are_refused_until_some_are_answered(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(actions, "MAX_QUEUED", 2)
    first = site.submit().json["rx_id"]
    site.submit()
    assert site.submit().outcome == (503, "actions_unavailable")
    assert len(site.written()) == 2

    (site.results / f"{first}.json").write_text("{}")

    assert site.submit().status == 202


# --- Following an action -----------------------------------------------------------------------


def result(rx_id: str = "rx-1", **changes: object) -> dict[str, object]:
    document: dict[str, object] = {
        "rx_id": rx_id,
        "status": "done",
        "refusal_reason": None,
        "exit_code": 0,
        "output_excerpt": "Ran now: succeeded.",
        "anomaly": None,
        "started_at": "2026-01-15T12:00:00Z",
        "finished_at": "2026-01-15T12:00:30Z",
        "verified": True,
    }
    return {**document, **changes}


def test_a_request_without_result_is_queued_even_once_nurse_removed_it(site: Site) -> None:
    rx_id = site.submit().json["rx_id"]
    site.written()[0].unlink()  # NURSE does so when it starts the action

    answer = site.get(f"{SUBMIT}/{rx_id}")

    assert answer.status == 200
    check_schema("PrescriptionResult", answer.json)
    assert answer.json["status"] == "queued"
    assert set(answer.json) == set(result())


def test_the_result_of_nurse_is_given(site: Site) -> None:
    rx_id = site.submit().json["rx_id"]
    (site.results / f"{rx_id}.json").write_text(json.dumps(result(rx_id)))

    answer = site.get(f"{SUBMIT}/{rx_id}")

    assert answer.json == result(rx_id)
    check_schema("PrescriptionResult", answer.json)


def test_a_result_is_given_after_a_restart_of_stetho(site: Site) -> None:
    (site.results / "rx-1.json").write_text(json.dumps(result()))

    assert site.get(f"{SUBMIT}/rx-1").json == result()


def test_queued_ends_after_two_hours_and_ten_minutes(site: Site) -> None:
    rx_id = site.submit().json["rx_id"]

    site.seconds += 2 * 3600 + 599
    assert site.get(f"{SUBMIT}/{rx_id}").json["status"] == "queued"
    site.seconds += 1
    assert site.get(f"{SUBMIT}/{rx_id}").outcome == (404, "not_found")


def test_a_restart_of_stetho_forgets_the_waiting_requests(site: Site) -> None:
    rx_id = site.submit().json["rx_id"]
    site.app = site.start(site.config)

    assert site.get(f"{SUBMIT}/{rx_id}").outcome == (404, "not_found")


def test_a_result_already_given_never_looks_queued_again(site: Site) -> None:
    rx_id = site.submit().json["rx_id"]
    path = site.results / f"{rx_id}.json"
    path.write_text(json.dumps(result(rx_id)))
    assert site.get(f"{SUBMIT}/{rx_id}").json["status"] == "done"

    path.unlink()  # NURSE removes old results

    assert site.get(f"{SUBMIT}/{rx_id}").outcome == (404, "not_found")


def test_the_memory_is_asked_before_the_result_is_read(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    rx_id = site.submit().json["rx_id"]
    read = exchange.read_result

    def read_then_forget(folder: Path, identifier: str) -> exchange.Document | None:
        found = read(folder, identifier)
        # As when an answer arrives just after the reading, and the request is then forgotten.
        site.seconds += actions.QUEUED_SECONDS
        return found

    monkeypatch.setattr(exchange, "read_result", read_then_forget)

    assert site.get(f"{SUBMIT}/{rx_id}").json["status"] == "queued"


@pytest.mark.parametrize("waiting", [True, False])
def test_a_results_folder_that_is_gone_is_not_a_missing_result(site: Site, waiting: bool) -> None:
    rx_id = site.submit().json["rx_id"] if waiting else "rx-1"
    (site.results / "_catalogue.json").unlink()
    site.results.rmdir()

    assert site.get(f"{SUBMIT}/{rx_id}").outcome == (503, "actions_unavailable")


@pytest.mark.parametrize(
    "rx_id", ["absent", "_log", "_catalogue", ".hidden", "-x", "a" * 65, "rx-1\n", "a b"]
)
def test_an_unknown_or_malformed_identifier_is_not_found(site: Site, rx_id: str) -> None:
    (site.results / "_log.json").write_text("[]")

    assert site.get(f"{SUBMIT}/{rx_id}").outcome == (404, "not_found")


@pytest.mark.parametrize(
    "changes",
    [
        {"rx_id": "another"},
        {"status": "finished"},
        {"status": None},
        {"refusal_reason": "Not A Code"},
        {"exit_code": "0"},
        {"exit_code": True},
        {"output_excerpt": "a" * 2049},
        {"output_excerpt": "\ud800"},
        {"output_excerpt": "a\udfff"},
        {"anomaly": "made_up"},
        {"anomaly": []},
        {"started_at": "today"},
        {"finished_at": 3},
        {"verified": "yes"},
        {"extra": MARKER},
    ],
)
def test_a_result_outside_the_contract_is_never_given(
    site: Site, changes: dict[str, object]
) -> None:
    (site.results / "rx-1.json").write_text(json.dumps({**result(), **changes}))

    answer = site.get(f"{SUBMIT}/rx-1")

    assert answer.outcome == (503, "actions_unavailable")
    assert MARKER not in answer.body.decode()


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"null", b"\xff", b"NaN", b"[" * 50000])
def test_a_damaged_result_is_not_a_queued_request(site: Site, content: bytes) -> None:
    rx_id = site.submit().json["rx_id"]
    (site.results / f"{rx_id}.json").write_bytes(content)

    assert site.get(f"{SUBMIT}/{rx_id}").outcome == (503, "actions_unavailable")


# --- The log -----------------------------------------------------------------------------------


def entry(rx_id: str = "rx-1", prescription: object = None) -> dict[str, object]:
    return {"prescription": prescription, "result": result(rx_id)}


def asked(**changes: object) -> dict[str, object]:
    document: dict[str, object] = {
        "rx_id": "rx-1",
        "action": "RERUN_JOB",
        "target": JOB,
        "origin": "manual",
        "requested_by": "shared",
        "created_at": "2026-01-15T12:00:00+00:00",
    }
    return {**document, **changes}


def test_the_log_of_nurse_is_given(site: Site) -> None:
    entries = [entry("rx-1", asked()), entry("rx-2")]
    (site.results / "_log.json").write_text(json.dumps(entries))

    answer = site.get("/api/v1/actions")

    assert (answer.status, answer.json) == (200, entries)
    for item in answer.json:
        check_schema("ActionLogEntry", item)


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{",
        "{}",
        json.dumps([entry()] * 101),
        json.dumps([1]),
        json.dumps([{"result": result()}]),
        json.dumps([{**entry(), "extra": MARKER}]),
        json.dumps([entry(prescription={"rx_id": "rx-1"})]),
        json.dumps([entry(prescription=asked(origin="other"))]),
        json.dumps([entry(prescription=asked(requested_by="a\nb"))]),
        json.dumps([entry(prescription=asked(target="--help"))]),
        json.dumps([entry(prescription=asked(created_at="now"))]),
        json.dumps([{"prescription": None, "result": None}]),
        json.dumps([{"prescription": None, "result": result(output_excerpt="\ud800")}]),
    ],
)
def test_a_log_that_is_absent_or_wrong_is_not_an_empty_one(site: Site, content: str | None) -> None:
    if content is not None:
        (site.results / "_log.json").write_text(content)

    answer = site.get("/api/v1/actions")

    assert answer.outcome == (503, "actions_unavailable")
    assert MARKER not in answer.body.decode()


# --- With the real NURSE -----------------------------------------------------------------------


class MadeUpHermes:
    def note(self, *_: object) -> tuple[str]:
        return ("noted",)


class MadeUpExecution:
    def run(self, *_: object) -> Outcome:
        return Outcome("done", exit_code=0, verified=True)


def test_nurse_reads_what_stetho_writes_and_stetho_what_nurse_answers(
    make_site: MakeSite, tmp_path: Path
) -> None:
    site = make_site("X-Remote-User")
    (tmp_path / "log").mkdir()
    settings = replace(
        load_settings(ROOT / "config" / "nurse.example.toml"),
        manual_actions=True,
        prescriptions_dir=site.prescriptions,
        results_dir=site.results,
        log_dir=tmp_path / "log",
    )
    records.create_state_files(settings.log_dir, records.load_state(settings.log_dir))
    waiting: list[Callable[[], None]] = []
    runner = Runner(MadeUpHermes(), MadeUpExecution(), lambda: site.moment, waiting.append)
    nurse = nurse_reception.Reception(
        settings,
        load_catalogue(ROOT / "config" / "actions.example.toml"),
        lambda: site.moment,
        check_hermes=lambda *_: None,
        runner=runner,
    )
    (site.results / "_catalogue.json").unlink()
    nurse.recover()
    nurse.run_once()  # publishes the summary that STETHO reads

    rx_id = site.submit(headers=[("X-Remote-User", "equipe")]).json["rx_id"]
    nurse.run_once()

    assert site.written() == []
    assert site.get(f"{SUBMIT}/{rx_id}").json["status"] == "queued"
    waiting.pop(0)()
    nurse.run_once()
    assert site.get(f"{SUBMIT}/{rx_id}").json["status"] == "done"
    (logged,) = site.get("/api/v1/actions").json
    assert logged["prescription"]["requested_by"] == "equipe"
    assert logged["result"]["rx_id"] == rx_id


def test_both_programs_agree_on_the_formats() -> None:
    assert patterns.PRESCRIPTION_ID.pattern == records.RX_ID.pattern
    assert patterns.REQUESTER.pattern == nurse_reception._REQUESTER.pattern
    assert exchange._TIMESTAMP.pattern == nurse_reception._TIMESTAMP.pattern
    assert exchange.SUMMARY_NAME == records.SUMMARY_NAME
    assert exchange.LOG_NAME == records.LOG_NAME
    assert set(exchange.STATUSES) == {*records.ENDED, "queued"}
    assert exchange._RESULT_FIELDS == records._RESULT_FIELDS
    assert exchange._PRESCRIPTION_FIELDS == nurse_reception._FIELDS
    assert exchange.LOG_ENTRIES == records.LOG_ACTIONS + records.LOG_REFUSALS
    assert actions.MAX_BODY_BYTES == nurse_reception.MAX_REQUEST_BYTES
    assert (
        list(exchange.STATUSES)
        == CONTRACT["components"]["schemas"]["PrescriptionResult"]["properties"]["status"]["enum"]
    )


def test_the_longest_request_fits_the_limit_of_nurse() -> None:
    longest = asked(
        rx_id=exchange.new_identifier(),
        action="A" * 64,
        target="a" * 64,
        requested_by="\U0001f600" * 64,
        created_at="2026-01-15T12:00:00.000000+00:00",
    )

    assert len(json.dumps(longest, ensure_ascii=True)) <= nurse_reception.MAX_REQUEST_BYTES
