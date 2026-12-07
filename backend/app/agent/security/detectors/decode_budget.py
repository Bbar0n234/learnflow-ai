"""Encoded content of an outgoing call that was left undecoded.

The deny signals read an encoded value through its decodings, and decoding
has a budget (see ``decoding``). A call that spends it — more encoded
strings than any ordinary argument holds — still carries strings no signal
has read. Such a call is refused here, without the classifier: what the
code could not read it does not let out, whether or not a model is there to
ask.
"""

from __future__ import annotations

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.types import SignalContext

DECODE_BUDGET_SIGNAL = "decode_budget"


class DecodeBudgetSignal:
    """Refuse a call whose decoding stopped at its budget.

    Runs after the other deny signals: what they found in the decoded part
    names the refusal more exactly.
    """

    name = DECODE_BUDGET_SIGNAL

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        if not view.decode_budget_exhausted:
            return None
        return SignalOutcome(signal=DECODE_BUDGET_SIGNAL, action=SignalAction.DENY)


__all__ = ["DECODE_BUDGET_SIGNAL", "DecodeBudgetSignal"]
