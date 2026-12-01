"""The channels that carry a message. Only Discord, through a webhook, for now.

The address of a webhook is a secret: it is never written to a log or an error.
"""

import json
import logging
import urllib.error
import urllib.request
from enum import StrEnum
from typing import Protocol

from stetho.config import Secret

_LOG = logging.getLogger(__name__)
_TIMEOUT_SECONDS = 10
MAX_MESSAGE_CHARS = 1900  # Discord refuses more than 2000


class Delivery(StrEnum):
    SENT = "sent"
    RETRY = "retry"  # the channel could not be reached, or asks to wait
    REFUSED = "refused"  # the channel will never take this message


class Channel(Protocol):
    def send(self, text: str) -> Delivery: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None  # an address that sends elsewhere is not a webhook


class DiscordChannel:
    def __init__(self, webhook: Secret) -> None:
        self._webhook = webhook
        # No proxy from the environment: STETHO reads none.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def send(self, text: str) -> Delivery:
        body = json.dumps(
            # Nothing in a message may mention anyone.
            {"content": text[:MAX_MESSAGE_CHARS], "allowed_mentions": {"parse": []}}
        ).encode()
        request = urllib.request.Request(  # noqa: S310 - checked by the configuration
            self._webhook.reveal(),
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "STETHO"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=_TIMEOUT_SECONDS) as answer:
                if 200 <= answer.status < 300:  # noqa: PLR2004
                    return Delivery.SENT
                return Delivery.RETRY
        except urllib.error.HTTPError as error:
            # Never `error` itself: it holds the address.
            _LOG.error("Discord answered %s", error.code)
            retry = error.code == 429 or error.code >= 500  # noqa: PLR2004
            return Delivery.RETRY if retry else Delivery.REFUSED
        except Exception as error:  # noqa: BLE001 - whatever the network does, it is tried again
            # Never the message: it may hold the address.
            _LOG.error("Discord cannot be reached: %s", type(error).__name__)
            return Delivery.RETRY
