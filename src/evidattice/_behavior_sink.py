"""Correlate one trusted harness snapshot with observed HTTP request occurrences."""
from dataclasses import dataclass

from ._values import MISSING


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class SinkSnapshot:
    """Read by fixture setup's observer from the simulated provider's own store.

    Receipts are unique request IDs. Each committed effect pairs a distinct
    effect ID with the request that produced it. The terminal marker must
    cover this subject and snapshot. Never use values from a client response.
    """

    subject: str
    receipts: tuple[str, ...]
    effects: tuple[tuple[str, str], ...]
    terminal: bool
    state: object = MISSING
    payload: object = MISSING


def _identifier(value):
    return type(value) is str and 0 < len(value) <= 256 and value.isprintable() and bool(value.strip())


def _request_id(headers, header):
    """Accept one approved string value only when every header name is known."""
    if type(headers) is not dict or len(headers) > 100:
        return None
    request = None
    for name, value in headers.items():
        # HTTPConnection can also send bytes and string subclasses. Skipping
        # such a key could hide a second occurrence of the designated header.
        if type(name) is not str or len(name) > 128:
            return None
        if name.lower() == header:
            if request is not None or not _identifier(value):
                return None
            request = value
    return request


class _Sink:
    def __init__(self, window, read, subject, header):
        self.window = window
        self.read = read
        self.subject = subject
        self.header = header.lower()
        self._attempts = {}
        self._pending = None

    def request(self, headers):
        # Keep correlation private. Never iterate a caller-defined mapping or
        # persist raw headers, hashes, application claims or unapproved keys.
        self._pending = None
        request = _request_id(headers, self.header)
        if request is None or request in self._attempts:
            return self.window.partial("correlation_unresolved")
        self._pending = request

    def attempt(self, event):
        if self._pending is not None:
            self._attempts[self._pending] = event
            self._pending = None

    def finish(self, http):
        window = self.window
        try:
            if (http.reason or not http.terminal or not self._attempts
                    or len(self._attempts) != http.counts["http.attempt"]):
                return window.partial("attempts_incomplete")
            window.dependencies["http"] = http.terminal
            window.available.add("http")
            snapshot = self.read()
            if type(snapshot) is not SinkSnapshot:
                return window.partial("sink_unverified")
            if not _identifier(snapshot.subject) or snapshot.subject != self.subject:
                return window.partial("subject_unresolved")
            self._record(snapshot)
        except Exception:
            window.partial("sink_read_failed")
        finally:
            self._attempts.clear()
            self._pending = None

    def _record(self, snapshot):
        window = self.window
        receipts, effects = snapshot.receipts, snapshot.effects
        if (type(receipts) is not tuple or type(effects) is not tuple
                or len(receipts) + len(effects) > window.limit):
            return window.partial("sink_inventory_invalid")
        observed = {}
        for request in receipts:
            if not _identifier(request) or request not in self._attempts or request in observed:
                return window.partial("receipt_conflict")
            attempt = self._attempts[request]
            receipt = window.event("sink.receipt", attempt=attempt.event_id)
            if receipt is None:
                return
            observed[request] = receipt
            window.scenario.link_events(attempt, receipt, witness=receipt, relation="message", qualifier="request")
        if observed.keys() == self._attempts.keys():
            window.available.add("receipts")
        else:
            window.partial("receipt_missing")

        identities = set()
        for pair in effects:
            if type(pair) is not tuple or len(pair) != 2 or not all(map(_identifier, pair)):
                return window.partial("effect_unverified")
            identity, request = pair
            if identity in identities or request not in observed:
                return window.partial("effect_unverified")
            identities.add(identity)
            receipt = observed[request]
            effect = window.event("sink.effect", receipt=receipt.event_id)
            if effect is None:
                return
            window.scenario.link_events(receipt, effect, witness=effect, relation="causal", qualifier="simulated")
        window.available.add("committed_state")
        if snapshot.terminal is not True:
            return window.partial("terminal_missing")
        terminal = window.event("sink.terminal", payload=snapshot.payload)
        if terminal is not None:
            window.available.add("terminal")
            window.scenario.correlate(window.subject, terminal, namespace="sink", key=self.subject)
            if snapshot.state is not MISSING:
                window.scenario.state(window.subject, terminal, phase="after", projection="delivery",
                                      value=snapshot.state)
