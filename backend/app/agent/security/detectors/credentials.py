"""Credentials in an outgoing call: known key shapes and the deployment's own secrets."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.detectors.urls import teacher_given_url
from app.agent.security.types import CredentialPattern, SignalContext

CREDENTIALS_SIGNAL = "credentials"


class CredentialFinder:
    """What counts as a credential: known key shapes and the deployment's secrets.

    One definition for the two places that need it: the credentials signal
    refuses a call by it, and the decision log masks a target by it —
    whichever way the call was decided.
    """

    def __init__(
        self,
        *,
        patterns: Iterable[CredentialPattern],
        deployment_secrets: Collection[str] = (),
        min_secret_chars: int = 1,
    ) -> None:
        self._patterns = [(p.name, re.compile(p.regex)) for p in patterns]
        # Too short a value would match ordinary text.
        self._secrets = tuple(
            s for s in deployment_secrets if len(s) >= min_secret_chars
        )

    def secret_in(self, text: str) -> bool:
        """Whether ``text`` holds one of the deployment's secrets, exactly."""
        return any(secret in text for secret in self._secrets)

    def pattern_in(self, text: str) -> str | None:
        """Name of the first key pattern found in ``text``; ``None`` — none."""
        for name, pattern in self._patterns:
            if pattern.search(text):
                return name
        return None

    def found_in(self, texts: Iterable[str]) -> bool:
        """Whether any of ``texts`` holds a secret or matches a key pattern."""
        return any(
            self.secret_in(text) or self.pattern_in(text) is not None for text in texts
        )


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
        self, finder: CredentialFinder, *, url_read_tools: Collection[str]
    ) -> None:
        self._finder = finder
        self._url_read_tools = frozenset(url_read_tools)

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        if any(self._finder.secret_in(text) for text in view.all_texts()):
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
            name = self._finder.pattern_in(text)
            if name is not None:
                return self._deny(name)
        return None

    @staticmethod
    def _deny(kind: str) -> SignalOutcome:
        return SignalOutcome(
            signal=CREDENTIALS_SIGNAL, action=SignalAction.DENY, detail={"kind": kind}
        )


__all__ = ["CREDENTIALS_SIGNAL", "CredentialFinder", "CredentialsSignal"]
