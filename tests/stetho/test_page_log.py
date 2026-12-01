"""The log of the actions on the status page."""

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from test_api import NOW, Api, config

from stetho import exchange
from stetho.config import Language
from stetho.i18n import load_translator
from stetho.web import routes

HOSTILE = '<img src=x onerror="alert(1)">'
LABEL = {"en": "Restart the gateway", "fr": "Redémarrer le gateway"}


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "_now", lambda: NOW)


def entry(
    *, asked: dict[str, object] | None = None, unreadable: bool = False, **result: object
) -> dict[str, object]:
    prescription = {
        "rx_id": "rx-1",
        "action": "RESTART_GATEWAY",
        "target": None,
        "origin": "manual",
        "requested_by": "equipe",
        "created_at": "2026-01-15T11:00:00Z",
        **(asked or {}),
    }
    answer = {
        "rx_id": "rx-1",
        "status": "done",
        "refusal_reason": None,
        "exit_code": 0,
        "output_excerpt": "made-up verdict line",
        "anomaly": None,
        "started_at": "2026-01-15T11:00:00Z",
        "finished_at": "2026-01-15T11:00:00Z",
        "verified": True,
        **result,
    }
    return {"prescription": None if unreadable else prescription, "result": answer}


class Page:
    def __init__(self, tmp_path: Path, language: str = "en") -> None:
        self.folder = tmp_path
        settings = config(language=language)
        object.__setattr__(settings.paths, "results_dir", tmp_path)
        self.api = Api(settings)

    def log(self, *entries: object) -> None:
        (self.folder / "_log.json").write_text(json.dumps(list(entries)))

    def labels(self) -> None:
        action = {
            "code": "RESTART_GATEWAY",
            "label": LABEL,
            "target": None,
            "auto": False,
            "restart": True,
        }
        summary = {
            "written_at": NOW.isoformat(),
            "actions_allowed": True,
            "restart_allowed_at": None,
            "actions": [action],
        }
        (self.folder / "_catalogue.json").write_text(json.dumps(summary))

    def html(self) -> str:
        answer = self.api.get("/")
        assert answer.status == 200
        return answer.body.decode()

    def rows(self) -> list[list[str]]:
        section = self.html().split('<details data-key="actions">')[1].split("</details>")[0]
        return [
            [re.sub(r"<[^>]+>", "", cell) for cell in re.findall(r"<td>(.*?)</td>", row, re.S)]
            for row in re.findall(r"<tr>\s*<td>(.*?</td>)\s*</tr>", section, re.S)
            for row in [f"<td>{row}"]
        ]


@pytest.fixture
def page(tmp_path: Path) -> Page:
    return Page(tmp_path)


def test_each_request_is_a_row_in_words(page: Page) -> None:
    page.labels()
    page.log(
        entry(),
        entry(
            asked={"action": "RERUN_JOB", "target": "111111111111"},
            status="refused",
            refusal_reason="busy",
        ),
    )

    assert page.rows() == [
        ["1 h ago", "Restart the gateway", "", "equipe", "Done."],
        ["1 h ago", "RERUN_JOB", "111111111111", "equipe", "Refused. Another action was running."],
    ]
    html = page.html()
    assert "Last actions (2)</summary>" in html
    assert 'title="2026-01-15 12:00:00 (Europe/Paris)"' in html


def test_the_code_replaces_the_label_while_nurse_gives_none(page: Page) -> None:
    page.log(entry())

    assert page.rows()[0][1] == "RESTART_GATEWAY"


@pytest.mark.parametrize(
    ("language", "label", "title"),
    [
        ("fr", "Redémarrer le gateway", "Dernières actions (1)"),
        ("es", "Restart the gateway", "Últimas acciones (1)"),
    ],
)
def test_the_log_is_in_the_language_or_the_label_in_english(
    tmp_path: Path, language: str, label: str, title: str
) -> None:
    page = Page(tmp_path, language)
    page.labels()
    page.log(entry())

    assert page.rows()[0][1] == label
    assert title in page.html()


@pytest.mark.parametrize("status", [s for s in exchange.STATUSES if s != "refused"])
def test_every_status_has_words(page: Page, status: str) -> None:
    page.log(entry(status=status))

    words = load_translator(Language.EN).text(f"page.log.outcome.{status}")
    assert page.rows()[0][4].replace("&#39;", "'") == words


@pytest.mark.parametrize("reason", ["made_up_reason", None])
def test_an_unknown_reason_is_said_unknown(page: Page, reason: str | None) -> None:
    page.log(entry(status="refused", refusal_reason=reason))

    assert page.rows()[0][4] == "Refused. The reason is not known to this page."


def test_a_request_that_nurse_could_not_read_has_a_row(page: Page) -> None:
    page.log(entry(unreadable=True, status="refused", refusal_reason="invalid_request"))

    assert page.rows() == [
        ["1 h ago", "Unreadable request", "", "", "Refused. The request was not valid."]
    ]


def test_the_command_output_is_not_shown(page: Page) -> None:
    page.log(entry())

    assert "made-up verdict line" not in page.html()


@pytest.mark.parametrize("finished", [None, "0001-01-01T00:00:00+23:00"])
def test_a_date_that_cannot_be_shown_leaves_the_page_whole(
    page: Page, finished: str | None
) -> None:
    page.log(entry(finished_at=finished))

    assert page.rows()[0][0] == ""
    assert page.rows()[0][4] == "Done."


def test_an_empty_log_says_so(page: Page) -> None:
    page.log()

    html = page.html()

    assert "Last actions (0)</summary>" in html
    assert "No action or refused request yet." in html
    assert "unavailable" not in html


@pytest.mark.parametrize(
    "content",
    [None, "", "{", "{}", json.dumps([{"result": None}]), json.dumps([entry()] * 101)],
)
def test_a_log_that_cannot_be_read_is_never_shown_empty(page: Page, content: Any) -> None:
    if content is not None:
        (page.folder / "_log.json").write_text(content)

    html = page.html()

    assert "The log of the actions is unavailable" in html
    assert "this does not mean that there was none" in html
    assert 'data-key="actions"' not in html
    assert "No action or refused request yet." not in html


def test_what_comes_from_the_log_is_escaped(page: Page) -> None:
    page.log(entry(asked={"requested_by": HOSTILE}))

    html = page.html()

    assert "<img" not in html
    assert "&lt;img src=x" in html


def test_a_refresh_keeps_the_log_open_and_its_position(page: Page) -> None:
    page.log(entry())

    html = page.html()
    content = html.split('<main id="content"')[1].split("</main>")[0]

    # The script keeps what has these two marks inside the content it replaces.
    assert '<details data-key="actions">' in content
    assert 'data-scroll="actions"' in content


# What belongs to a request being followed, not to the history.
_PRESENT = {
    Language.EN: ("check", "now", "is running", "may still"),
    Language.FR: ("vérifiez", "tout de suite", "est en cours", "peut-être encore"),
    Language.ES: ("comprueba", "compruébalo", "ahora", "puede que siga"),
}


@pytest.mark.parametrize("language", list(Language))
def test_the_history_never_speaks_of_the_present(language: Language) -> None:
    translator = load_translator(language)
    keys = [f"page.log.outcome.{status}" for status in exchange.STATUSES]
    keys += [f"page.log.reason.{reason}" for reason in exchange.REFUSAL_REASONS]

    for key in keys:
        words = translator.text(key).lower()
        assert not [part for part in _PRESENT[language] if re.search(rf"\b{part}\b", words)], key


def test_the_keyboard_can_reach_the_table_and_keeps_its_place(page: Page) -> None:
    page.log(entry())
    script = (Path(routes.__file__).parent / "static" / "page.js").read_text("utf-8")

    assert 'data-scroll="actions" tabindex="0" role="region" aria-label="Last actions"' in (
        page.html()
    )
    assert "if (element?.dataset?.scroll) return" in script


@pytest.mark.parametrize("kind", ["folder", "pipe"])
def test_reading_what_is_not_a_file_leaves_nothing_open(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "_log.json"
    if kind == "folder":
        path.mkdir()
    else:
        os.mkfifo(path)
    descriptors = Path("/proc/self/fd")
    before = len(list(descriptors.iterdir()))

    for _ in range(20):
        with pytest.raises(exchange.UnreadableError):
            exchange.read_log(tmp_path)

    assert len(list(descriptors.iterdir())) == before
