"""The buttons of the status page, as the server renders them. The script is only read."""

import ast
import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_api import CONTRACT, NOW, Api, FakeSensor, config, result, run_probe

from nurse import reception as nurse_reception
from stetho.results import Item, Status
from stetho.web import routes

STATIC = Path(__file__).parents[2] / "stetho" / "web" / "static"
HOSTILE = '"><script>alert(1)</script>'
RESTART = {
    "code": "RESTART_GATEWAY",
    "label": {"en": "Restart the gateway", "fr": "Redémarrer le gateway"},
    "target": None,
    "restart": True,
}
OTHER = {"code": "OTHER_ONE", "label": {"en": "Other one"}, "target": None, "restart": False}
RERUN = {"code": "RERUN_JOB", "label": {"en": "Run again"}, "target": "cron_job", "restart": False}


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "_now", lambda: NOW)


class Page:
    def __init__(self, tmp_path: Path, language: str = "en") -> None:
        self.summary = tmp_path / "_catalogue.json"
        settings = config(language=language)
        object.__setattr__(settings.paths, "results_dir", tmp_path)
        self.api = Api(settings)

    def nurse_says(self, *actions: object, **changes: object) -> None:
        document: dict[str, object] = {
            "written_at": NOW.isoformat(),
            "actions_allowed": True,
            "restart_allowed_at": None,
            "actions": list(actions),
        }
        self.summary.write_text(json.dumps({**document, **changes}))

    def diagnosis(self, card: tuple[str, ...] = (), element: tuple[str, ...] = ()) -> None:
        items: tuple[Item, ...] = ()
        if element:
            items = (
                Item(
                    id="element",
                    label="An element",
                    status=Status.WARN,
                    summary="Something",
                    actions=element,
                ),
            )
        sensor = result("one", Status.WARN, title="A card", actions=card, items=items)
        self.api.store.publish(run_probe(self.api.config, [FakeSensor("one", sensor)]))

    def html(self) -> str:
        answer = self.api.get("/")
        assert answer.status == 200
        return answer.body.decode()

    def buttons(self) -> list[str]:
        return re.findall(r'<button type="button" data-action="([^"]*)"', self.html())


@pytest.fixture
def page(tmp_path: Path) -> Page:
    return Page(tmp_path)


def test_a_card_offers_the_actions_of_its_diagnosis_that_nurse_can_run(page: Page) -> None:
    page.nurse_says(RESTART, OTHER)
    page.diagnosis(card=("RESTART_GATEWAY", "UNKNOWN_TO_NURSE"))

    html = page.html()

    assert page.buttons() == ["RESTART_GATEWAY"]
    assert 'data-subject="A card" data-restart>Restart the gateway</button>' in html
    assert 'data-focus="one:RESTART_GATEWAY"' in html


def test_an_element_has_its_own_button(page: Page) -> None:
    page.nurse_says(RESTART, OTHER)
    page.diagnosis(card=("OTHER_ONE",), element=("RESTART_GATEWAY",))

    html = page.html()

    assert page.buttons() == ["OTHER_ONE", "RESTART_GATEWAY"]
    assert 'data-focus="one/element:RESTART_GATEWAY"' in html
    assert 'data-subject="A card · An element"' in html


def test_buttons_are_hidden_until_the_script_shows_them(page: Page) -> None:
    page.nurse_says(OTHER)
    page.diagnosis(card=("OTHER_ONE",))

    assert '<div class="actions" data-actions hidden>' in page.html()


def test_the_problem_table_has_no_button(page: Page) -> None:
    page.nurse_says(OTHER)
    page.diagnosis(card=("OTHER_ONE",))

    table = page.html().split('<table id="problems">')[1].split("</table>")[0]

    assert "data-action" not in table


def test_no_button_for_an_action_that_needs_a_target(page: Page) -> None:
    page.nurse_says(RERUN)
    page.diagnosis(card=("RERUN_JOB",))

    assert page.buttons() == []


@pytest.mark.parametrize(
    "changes",
    [
        {"actions_allowed": False},
        {"written_at": (NOW - timedelta(minutes=2, seconds=1)).isoformat()},
        {"written_at": None},
        {"restart_allowed_at": "soon"},
        {"actions": None},
        {"actions": [OTHER, OTHER]},
        {"actions": [OTHER, {**RESTART, "argv": ["x"]}]},
        {"actions": [{**OTHER, "code": "bad code"}]},
        {"actions": [{**OTHER, "label": {}}]},
        {"actions": [{**OTHER, "label": {"fr": "x"}}]},
        {"actions": [{**OTHER, "label": {"en": ""}}]},
        {"actions": [{**OTHER, "label": {"en": "\ud800"}}]},
        {"actions": [{**OTHER, "label": {"en": "x", "de": "y"}}]},
        {"actions": [{**OTHER, "target": []}]},
        {"actions": [{**OTHER, "restart": "no"}]},
    ],
)
def test_no_button_without_a_sound_and_recent_summary(page: Page, changes: dict[str, Any]) -> None:
    page.nurse_says(OTHER, **changes)
    page.diagnosis(card=("OTHER_ONE",))

    assert page.buttons() == []


def test_no_button_without_a_summary(page: Page) -> None:
    page.diagnosis(card=("OTHER_ONE",))

    assert page.buttons() == []


def test_no_button_on_a_stale_report(page: Page) -> None:
    page.nurse_says(OTHER)
    page.diagnosis(card=("OTHER_ONE",))
    page.api.time.seconds += 1000

    assert page.buttons() == []


@pytest.mark.parametrize(
    ("language", "label"),
    [("en", "Restart the gateway"), ("fr", "Redémarrer le gateway"), ("es", "Restart the gateway")],
)
def test_the_label_is_in_the_language_or_in_english(
    tmp_path: Path, language: str, label: str
) -> None:
    page = Page(tmp_path, language)
    page.nurse_says(RESTART)
    page.diagnosis(card=("RESTART_GATEWAY",))

    assert f">{label}</button>" in page.html()


@pytest.mark.parametrize(("ahead", "left"), [(90, 90), (0.4, 1)])
def test_a_restart_too_soon_waits_with_a_countdown(page: Page, ahead: float, left: int) -> None:
    allowed = (NOW + timedelta(seconds=ahead)).isoformat()
    page.nurse_says(RESTART, OTHER, restart_allowed_at=allowed)
    page.diagnosis(card=("RESTART_GATEWAY", "OTHER_ONE"))

    html = page.html()

    assert f'data-restart data-wait="{left}" disabled>' in html
    assert f"Possible in <span data-countdown>{left}</span> s" in html
    assert html.count("disabled>") == 1  # the other action does not wait


@pytest.mark.parametrize("ago", [0, 30])
def test_a_past_time_blocks_no_restart(page: Page, ago: int) -> None:
    allowed = (NOW - timedelta(seconds=ago)).isoformat()
    page.nurse_says(RESTART, restart_allowed_at=allowed)
    page.diagnosis(card=("RESTART_GATEWAY",))

    html = page.html()

    assert page.buttons() == ["RESTART_GATEWAY"]
    assert "data-wait" not in html
    assert "data-countdown" not in html


def test_a_label_of_nurse_is_escaped(page: Page) -> None:
    page.nurse_says({**OTHER, "label": {"en": HOSTILE}})
    page.diagnosis(card=("OTHER_ONE",))

    assert "<script>alert" not in page.html()


def test_the_dialog_and_the_requests_are_outside_the_refreshed_content(page: Page) -> None:
    html = page.html()
    content = html.split('<main id="content"')[1].split("</main>")[0]

    for part in ('id="confirm"', 'id="requests"', 'id="texts"', 'id="script-missing"'):
        assert part in html
        assert part not in content


@pytest.mark.parametrize("language", ["en", "fr", "es"])
def test_every_text_the_script_asks_for_is_on_the_page(tmp_path: Path, language: str) -> None:
    html = Page(tmp_path, language).html()
    given = dict(re.findall(r'data-text="([^"]*)">([^<]*)<', html))

    for name in ("outdated", "unknown-status", "reason-other"):
        assert given[name]
    for outcome in routes._OUTCOMES:
        assert given[f"outcome-{outcome}"]
    script = (STATIC / "page.js").read_text(encoding="utf-8")
    for name in re.findall(r'text\("([a-z_-]+)"\)', script):
        assert name in given


def strings(node: ast.AST) -> set[str]:
    return {
        item.value
        for item in ast.walk(node)
        if isinstance(item, ast.Constant)
        and isinstance(item.value, str)
        and re.fullmatch(r"[a-z]+(_[a-z]+)+|busy|expired|duplicate", item.value)
    }


def refusals_of_nurse() -> set[str]:
    """Read in the code of NURSE, so that a new reason cannot be forgotten."""
    folder = Path(nurse_reception.__file__).parent
    found: set[str] = set()
    for node in ast.walk(ast.parse((folder / "reception.py").read_text("utf-8"))):
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant):
            found |= strings(node.value)
        if isinstance(node, ast.Assign) and [ast.unparse(t) for t in node.targets] == ["reason"]:
            found |= strings(node.value)
    # The reasons of Hermes are constants of the module.
    for node in ast.parse((folder / "hermes.py").read_text("utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            found |= strings(node.value)
    for node in ast.walk(ast.parse((folder / "execution.py").read_text("utf-8"))):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "_refused":
            found |= strings(node)
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "_NOTHING_RAN":
            found |= strings(node.value)
    return found


def test_every_refusal_of_nurse_has_a_text() -> None:
    found = refusals_of_nurse()

    assert {"busy", "not_relevant", "state_unreadable", "docker_failed", "proxy_denied"} <= found
    assert found == set(routes._REFUSAL_REASONS) - {"other"}


def test_the_script_sends_a_request_once_and_only_after_the_confirmation() -> None:
    script = (STATIC / "page.js").read_text(encoding="utf-8")

    assert script.count('method: "POST"') == 1
    assert script.count("runAsked()") == 2  # its definition, and the button of the dialog
    assert script.count("send(request)") == 2
    # Checked again just before the sending, and never on the second click of one gesture.
    assert "if (!stillOffered(request)) {" in script
    assert "event.detail <= 1 && performance.now() - opened.at >= ARM_MS" in script
    assert "confirm(" not in script  # never a dialog of the browser


def test_only_a_new_line_moves_the_page() -> None:
    script = (STATIC / "page.js").read_text(encoding="utf-8")

    assert script.count("scrollIntoView") == 1
    assert 'line.scrollIntoView({ block: "nearest" })' in script


def test_not_sent_is_said_only_for_the_errors_of_stetho_that_write_nothing() -> None:
    script = (STATIC / "page.js").read_text(encoding="utf-8")
    table = script.split("const NOT_SENT = {")[1].split("};")[0]
    named = set(re.findall(r'"([a-z_]+)"', table))
    codes = set(CONTRACT["components"]["schemas"]["Error"]["properties"]["code"]["enum"])

    # `internal_error` leaves a doubt; `not_found` cannot answer a submission.
    assert named == codes - {"internal_error", "not_found"}
    assert "504" not in table


def test_the_warning_of_the_dialog_is_part_of_its_description(page: Page) -> None:
    html = page.html()
    described = html.split('<div id="confirm-description">')[1].split("</div>")[0]

    assert 'aria-describedby="confirm-description"' in html
    assert "data-confirm-subject" in described
    assert "data-confirm-restart" in described
