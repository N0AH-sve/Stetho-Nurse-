"""The channel of Discord, with a stand-in for the network."""

import http.client
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from stetho.alerts.channel import Delivery, DiscordChannel
from stetho.config import ConfigError, Secret, parse_config

NEEDLE = "made-up-0123"
ADDRESS = f"https://discord.com/api/webhooks/123/{NEEDLE}"
EXAMPLE = Path(__file__).parents[2] / "config" / "stetho.example.yaml"


class Answer:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> "Answer":
        return self

    def __exit__(self, *_: object) -> None:
        return None


class Network:
    """What `opener.open` does: records the request and answers as told."""

    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float] = []

    def open(self, request: urllib.request.Request, timeout: float) -> Any:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def channel(outcome: object) -> tuple[DiscordChannel, Network]:
    discord = DiscordChannel(Secret(ADDRESS))
    network = Network(outcome)
    discord._opener = network  # type: ignore[assignment]  # the only part that uses the network
    return discord, network


def test_a_message_is_posted_to_the_webhook_and_mentions_nobody() -> None:
    discord, network = channel(Answer(204))

    assert discord.send("@everyone hello") is Delivery.SENT

    (request,) = network.requests
    assert (request.full_url, request.get_method()) == (ADDRESS, "POST")
    assert json.loads(cast(bytes, request.data)) == {
        "content": "@everyone hello",
        "allowed_mentions": {"parse": []},
    }
    assert request.get_header("Content-type") == "application/json"
    assert network.timeouts == [10]


def test_a_text_that_is_too_long_is_cut() -> None:
    discord, network = channel(Answer(204))

    discord.send("x" * 5000)

    assert len(json.loads(cast(bytes, network.requests[0].data))["content"]) == 1900


@pytest.mark.parametrize(
    ("outcome", "delivery"),
    [
        (Answer(500), Delivery.RETRY),
        (urllib.error.HTTPError(ADDRESS, 429, "x", {}, None), Delivery.RETRY),  # type: ignore[arg-type]
        (urllib.error.HTTPError(ADDRESS, 503, "x", {}, None), Delivery.RETRY),  # type: ignore[arg-type]
        (urllib.error.HTTPError(ADDRESS, 404, "x", {}, None), Delivery.REFUSED),  # type: ignore[arg-type]
        (urllib.error.HTTPError(ADDRESS, 400, "x", {}, None), Delivery.REFUSED),  # type: ignore[arg-type]
        (urllib.error.HTTPError(ADDRESS, 302, "x", {}, None), Delivery.REFUSED),  # type: ignore[arg-type]
        (urllib.error.URLError(f"cannot reach {ADDRESS}"), Delivery.RETRY),
        (TimeoutError(ADDRESS), Delivery.RETRY),
        (ConnectionResetError(ADDRESS), Delivery.RETRY),
        (ValueError(ADDRESS), Delivery.RETRY),
        (http.client.BadStatusLine(ADDRESS), Delivery.RETRY),
        (http.client.IncompleteRead(b"", 5), Delivery.RETRY),
        (RuntimeError(ADDRESS), Delivery.RETRY),
    ],
)
def test_each_failure_has_its_outcome_and_never_writes_the_address(
    outcome: object, delivery: Delivery, caplog: pytest.LogCaptureFixture
) -> None:
    discord, _ = channel(outcome)

    assert discord.send("x") is delivery
    assert NEEDLE not in caplog.text
    assert "webhooks" not in caplog.text


def test_the_secret_is_not_in_what_is_printed() -> None:
    assert NEEDLE not in repr(DiscordChannel(Secret(ADDRESS)).__dict__["_webhook"])


def test_no_redirection_and_no_proxy_of_the_environment_are_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    handlers = getattr(DiscordChannel(Secret(ADDRESS))._opener, "handlers", [])

    names = {type(handler).__name__ for handler in handlers}
    # An empty proxy handler adds nothing, and replaces the one that reads the environment.
    assert not any(isinstance(handler, urllib.request.ProxyHandler) for handler in handlers)
    assert "_NoRedirect" in names
    assert "HTTPRedirectHandler" not in names


def settings(webhook: str) -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text("utf-8"))
    document["alerts"]["discord"]["webhook_url"] = webhook
    return document


@pytest.mark.parametrize(
    "webhook",
    ["", ADDRESS, "https://discordapp.com/api/webhooks/9/abc_DEF-1"],
)
def test_the_address_of_a_discord_webhook_is_accepted(webhook: str) -> None:
    assert parse_config(settings(webhook)).alerts.discord_webhook_url.reveal() == webhook


@pytest.mark.parametrize(
    "webhook",
    [
        "http://discord.com/api/webhooks/1/abc",
        "https://example.invalid/api/webhooks/1/abc",
        "https://discord.com.example.invalid/api/webhooks/1/abc",
        "https://discord.com@example.invalid/api/webhooks/1/abc",
        "https://discord.com/api/webhooks/1/abc?x=1",
        "https://discord.com/api/webhooks/1/abc/",
        "https://discord.com/api/webhooks/x/abc",
        "https://discord.com/api/webhooks/1/abc\n",
        "ftp://discord.com/api/webhooks/1/abc",
        "not an address",
        "https://127.0.0.1/api/webhooks/1/abc",
    ],
)
def test_any_other_address_stops_stetho_without_being_quoted(webhook: str) -> None:
    with pytest.raises(ConfigError) as caught:
        parse_config(settings(webhook))

    assert str(caught.value) == (
        "alerts.discord.webhook_url: must be empty or the address of a Discord webhook"
    )
