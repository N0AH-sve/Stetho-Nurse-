"""The Actions tab: the actions without target, offered whatever the diagnosis."""

import json
import re
from dataclasses import fields
from pathlib import Path

import pytest
from test_api import NOW, FakeSensor, result, run_probe
from test_page_actions import OTHER, RERUN, RESTART, Page
from test_page_log import entry

from stetho.config import ModulesSettings
from stetho.results import Status
from stetho.web import routes
from stetho.web.page import _TOOLS


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "_now", lambda: NOW)


class Tools(Page):
    def healthy(self) -> None:
        gateway = result("gateway", Status.OK, title="Gateway", summary="Running")
        self.api.store.publish(run_probe(self.api.config, [FakeSensor("gateway", gateway)]))

    def log(self, *entries: object) -> None:
        (self.summary.parent / "_log.json").write_text(json.dumps(list(entries)))

    def tab(self) -> str:
        return self.html().split('<section id="tab-tools"')[1].split("</section>")[0]

    def tool_buttons(self) -> list[str]:
        return re.findall(r'data-action="([^"]*)"', self.tab())


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)


def test_the_tab_follows_the_state_tab(tools: Tools) -> None:
    tools.healthy()

    nav = tools.html().split('<nav class="tabs"')[1].split("</nav>")[0]

    assert re.findall(r'data-tab="([^"]*)"', nav)[:2] == ["state", "tools"]


def test_every_action_without_target_is_offered_on_a_healthy_hermes(tools: Tools) -> None:
    tools.nurse_says(RESTART, OTHER, RERUN)
    tools.healthy()

    assert tools.tool_buttons() == ["RESTART_GATEWAY", "OTHER_ONE"]
    assert tools.buttons() == []  # the cards still offer only what the diagnosis asks


def test_a_restart_of_the_tab_is_confirmed_as_a_restart_and_waits(tools: Tools) -> None:
    tools.nurse_says(RESTART, restart_allowed_at="2026-01-15T12:01:00+00:00")
    tools.healthy()

    tab = tools.tab()

    assert "data-restart" in tab
    assert 'data-focus="tools/RESTART_GATEWAY:RESTART_GATEWAY"' in tab
    assert "data-wait=" in tab
    assert "disabled" in tab
    assert "data-actions hidden" in tab  # until the script shows them


def test_the_gateway_card_gives_the_context(tools: Tools) -> None:
    tools.nurse_says(RESTART)
    tools.healthy()

    assert "Gateway" in tools.tab()
    assert "Running" in tools.tab()


def rows(tools: Tools) -> list[str]:
    return tools.tab().split("<tbody>")[1].split("<tr>")[1:]


def test_the_last_run_is_the_most_recent_action_that_started(tools: Tools) -> None:
    tools.nurse_says(RESTART, OTHER)
    tools.healthy()
    tools.log(
        # A refused request never ran, whatever its place in the log.
        entry(status="refused", refusal_reason="too_soon", exit_code=None, started_at=None),
        entry(unreadable=True),
        entry(status="failed", exit_code=1),
        entry(),
    )

    first, second = rows(tools)

    assert "The action failed." in first
    assert "Refused." not in first
    assert "<time" in first
    assert "Not in the log of NURSE." in second


def test_a_refusal_of_docker_after_the_start_is_a_run(tools: Tools) -> None:
    tools.nurse_says(RESTART)
    tools.healthy()
    tools.log(entry(status="refused", refusal_reason="docker_failed", exit_code=None))

    assert "Refused." in rows(tools)[0]


def test_an_unreadable_log_is_not_a_never_run_action(tools: Tools) -> None:
    tools.nurse_says(RESTART)
    tools.healthy()

    assert "Unknown: the log of NURSE cannot be read." in tools.tab()


@pytest.mark.parametrize("summary", [False, True])
def test_no_button_without_a_summary_that_allows_actions(tools: Tools, summary: bool) -> None:
    if summary:
        tools.nurse_says(RESTART, actions_allowed=False)
    tools.healthy()

    assert tools.tool_buttons() == []
    assert "Actions are unavailable" in tools.tab()


def test_no_button_on_outdated_data(tools: Tools) -> None:
    tools.nurse_says(RESTART)
    tools.healthy()
    tools.api.time.seconds += 1000

    assert tools.tool_buttons() == []
    assert "No action on outdated data" in tools.tab()


def test_no_button_before_the_first_reading(tools: Tools) -> None:
    tools.nurse_says(RESTART)

    assert tools.tool_buttons() == []
    assert "No action before the first reading of Hermes." in tools.tab()


def test_a_button_on_a_card_and_in_the_tab_are_two_copies(tools: Tools) -> None:
    tools.nurse_says(RESTART)
    tools.diagnosis(card=("RESTART_GATEWAY",))

    focus = re.findall(r'data-action="RESTART_GATEWAY" data-focus="([^"]*)"', tools.html())

    assert "tools/RESTART_GATEWAY:RESTART_GATEWAY" in focus
    assert "one:RESTART_GATEWAY" in focus
    assert len(set(focus)) == len(focus)


def test_no_module_can_take_the_keys_of_the_tab() -> None:
    assert _TOOLS not in {field.name for field in fields(ModulesSettings)}


def test_a_catalogue_of_targeted_actions_only_says_so(tools: Tools) -> None:
    tools.nurse_says(RERUN)
    tools.healthy()

    assert tools.tool_buttons() == []
    assert "no action that applies to the whole of Hermes" in tools.tab()


def test_the_tab_is_in_the_language_of_the_installation(tmp_path: Path) -> None:
    tools = Tools(tmp_path, language="fr")
    tools.nurse_says(RESTART)
    tools.healthy()

    tab = tools.tab()

    assert "Redémarrer le gateway" in tab
    assert "Inconnue : le journal de NURSE" in tab
    assert 'data-tab="tools">Actions</a>' in tools.html()
