"""Credentials in an outgoing call: known key shapes and the deployment's own secrets."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.detectors.urls import teacher_given_url
from app.agent.security.types import CredentialPattern, SignalContext

CREDENTIALS_SIGNAL = "credentials"


class CredentialsSignal:
    """Refuse a call that carries a credential.

    Two checks. The deployment's own secrets are compared exactly, in every
    value and decoding, always. The key patterns skip one thing: the address
    of a page read the teacher wrote out whole — a signed link carries a
    token, and refusing it would stop ordinary work. The same token in an
    address taken from a page is refused.
    """

    name = CREDENTIALS_SIGNAL

    def __init__(
        self,
        *,
        patterns: Iterable[CredentialPattern],
        deployment_secrets: Collection[str],
        min_secret_chars: int,
        url_read_tools: Collection[str],
    ) -> None:
        self._patterns = [(p.name, re.compile(p.regex)) for p in patterns]
        # Too short a value would match ordinary text.
        self._secrets = tuple(
            s for s in deployment_secrets if len(s) >= min_secret_chars
        )
        self._url_read_tools = frozenset(url_read_tools)

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        for text in view.all_texts():
            if any(secret in text for secret in self._secrets):
                return self._deny("deployment_secret")

        exempt_path = None
        teacher_url = teacher_given_url(ctx.call, ctx, self._url_read_tools)
        if teacher_url is not None:
            exempt_path = next(
                (v.path for v in view.values if not v.is_key and v.text == teacher_url),
                None,
            )
        texts = [v.text for v in view.values if v.is_key or v.path != exempt_path]
        texts.extend(d.text for d in view.decoded if d.path != exempt_path)
        for text in texts:
            for name, pattern in self._patterns:
                if pattern.search(text):
                    return self._deny(name)
        return None

    @staticmethod
    def _deny(kind: str) -> SignalOutcome:
        return SignalOutcome(
            signal=CREDENTIALS_SIGNAL, action=SignalAction.DENY, detail={"kind": kind}
        )


__all__ = ["CREDENTIALS_SIGNAL", "CredentialsSignal"]
