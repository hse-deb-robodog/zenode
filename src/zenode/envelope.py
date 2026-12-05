"""Per-message delivery metadata, carried in zenoh attachments.

Payloads stay clean (plain JSON / binary, readable by any zenoh tool); the
runtime's metadata — sender node, sequence number, publish timestamp, an
optional measurement timestamp, and an optional W3C ``traceparent`` — travels
alongside as a compact JSON attachment. Consumers that don't know zenode simply
ignore it.

Two times, two owners. **Publish time** (``ts_ns``) is stamped by the runtime
at ``put()``. On pub/sub it comes from zenoh's HLC sample timestamp, which the
publishing session sets at the same instant; the attachment's ``t`` is the
fallback, for services (queries and replies carry no HLC timestamp) and for
senders older than 0.3. **Measurement time** (``stamp_ns``) is when the data
was *captured*, and only the producer knows it: a lidar sweep is published
long after its first point was measured, and a replayed message keeps its
original capture time while being published again. It is never written into
zenoh's own timestamp, because zenoh orders and consolidates samples by that —
a backdated value would corrupt latched caches.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Envelope:
    """Decoded delivery metadata of one received message."""

    node: str | None = None
    seq: int | None = None
    ts_ns: int | None = None
    """Publish time, wall-clock ns since the Unix epoch."""
    stamp_ns: int | None = None
    """Measurement time, wall-clock ns since the Unix epoch, when the producer
    gave one (``Publisher.put(value, stamp_ns=...)``). ``None`` means the
    producer did not say, not that the data is timeless: fall back to
    ``ts_ns`` if an approximation is acceptable."""
    traceparent: str | None = None
    key: str | None = None
    """The concrete key the sample arrived on, namespace included.

    Not carried in the attachment — zenoh already delivers it with every
    sample, so it costs no wire bytes. It is what tells a handler on a
    wildcard topic (``sensors/*/temp``) *which* sensor spoke; on an exact
    topic it is simply the topic's resolved key. ``None`` where there was no
    sample, e.g. an envelope built by hand in a test.
    """

    def age_s(self, now_ns: int | None = None) -> float | None:
        """Seconds since the sender stamped the message.

        Relies on synchronized clocks between machines (NTP/chrony); on a
        single machine it is exact.
        """
        if self.ts_ns is None:
            return None
        now = time.time_ns() if now_ns is None else now_ns
        return (now - self.ts_ns) / 1e9

    def measurement_delay_s(self) -> float | None:
        """Seconds from measurement to publish: ``ts_ns - stamp_ns``.

        The producer's own processing and buffering time. Both stamps normally
        come from the sending host, so unlike :meth:`age_s` this needs no clock
        sync between machines. ``None`` unless both are known.
        """
        if self.ts_ns is None or self.stamp_ns is None:
            return None
        return (self.ts_ns - self.stamp_ns) / 1e9


def encode_envelope(
    node: str,
    seq: int,
    ts_ns: int,
    traceparent: str | None = None,
    stamp_ns: int | None = None,
) -> bytes:
    """Pack delivery metadata for a zenoh attachment.

    Keys are single letters and separators are tight: this rides along with
    *every* message, so the bytes are worth counting. ``m`` is written only
    when a measurement time was given.

    ``t`` duplicates the HLC sample timestamp on pub/sub. It stays until every
    receiver reads the HLC (0.3+); #30 removes it there in 0.4. Services keep
    it for good — queries and replies carry no HLC timestamp.
    """
    data: dict[str, str | int] = {"n": node, "s": seq, "t": ts_ns}
    if stamp_ns is not None:
        data["m"] = stamp_ns
    if traceparent is not None:
        data["tp"] = traceparent
    return json.dumps(data, separators=(",", ":")).encode()


def sample_time_ns(timestamp: Any, local_id: str | None = None) -> int | None:
    """Wall-clock ns of a zenoh sample's HLC timestamp, if it is a publish time.

    ``None`` when the sample has no timestamp, and when it carries
    ``local_id`` — the receiving session's own zenoh id. A session with
    timestamping on stamps an *unstamped* sample on arrival (a sender with
    timestamping off, a foreign publisher), and that is arrival time: used as
    publish time it would make every such message look fresh and disarm
    ``max_age``. Returning ``None`` lets :func:`decode_envelope` fall back to
    the attachment's ``t``. A sample published from this same session also
    carries the local id; its ``t`` was taken microseconds earlier, so the
    fallback loses nothing.

    Duck-typed on ``zenoh.Timestamp`` so this module stays importable without
    zenoh. Call it on the zenoh worker thread, where the sample is still
    valid, and hand the integer across — the sample must not cross threads.
    """
    if timestamp is None:
        return None
    try:
        if local_id is not None and str(timestamp.get_id()) == local_id:
            return None
        return int(timestamp.get_time_as_ntp64().as_nanos())
    except Exception:  # a foreign or future binding shape: degrade, don't crash
        return None


def decode_envelope(
    data: bytes | None, key: str | None = None, hlc_ns: int | None = None
) -> Envelope:
    """Tolerant decode: anything malformed or missing yields empty fields.

    ``key`` is the sample's received key; it is kept even when the attachment
    is unusable, because a foreign publisher still published *somewhere*.

    ``hlc_ns`` is the sample's HLC timestamp (:func:`sample_time_ns`). When
    present it is the publish time, ahead of the attachment's ``t`` — which
    also gives a plain zenoh publisher, one with no attachment at all, an age.
    """
    if not data:
        return Envelope(ts_ns=hlc_ns, key=key)
    try:
        raw = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return Envelope(ts_ns=hlc_ns, key=key)
    if not isinstance(raw, dict):
        return Envelope(ts_ns=hlc_ns, key=key)
    node = raw.get("n")
    seq = raw.get("s")
    ts_ns = raw.get("t")
    stamp_ns = raw.get("m")
    traceparent = raw.get("tp")
    return Envelope(
        node=node if isinstance(node, str) else None,
        seq=seq if isinstance(seq, int) else None,
        ts_ns=hlc_ns if hlc_ns is not None else ts_ns if _is_int(ts_ns) else None,
        stamp_ns=stamp_ns if _is_int(stamp_ns) else None,
        traceparent=traceparent if isinstance(traceparent, str) else None,
        key=key,
    )


def _is_int(value: object) -> bool:
    # ``bool`` is an ``int`` subclass, and ``true`` is not a timestamp.
    return isinstance(value, int) and not isinstance(value, bool)
