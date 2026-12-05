import json
import time
from types import SimpleNamespace

from zenode.envelope import Envelope, decode_envelope, encode_envelope, sample_time_ns


def test_roundtrip():
    ts = time.time_ns()
    env = decode_envelope(encode_envelope("nav", 7, ts, "00-abc-def-01"))
    assert env == Envelope(node="nav", seq=7, ts_ns=ts, traceparent="00-abc-def-01")


def test_age():
    env = decode_envelope(encode_envelope("nav", 1, time.time_ns() - 500_000_000))
    age = env.age_s()
    assert age is not None and 0.4 < age < 1.0


def test_tolerant_decode():
    assert decode_envelope(None) == Envelope()
    assert decode_envelope(b"") == Envelope()
    assert decode_envelope(b"not json") == Envelope()
    assert decode_envelope(b"[1,2]") == Envelope()
    assert decode_envelope(b'{"n": 42, "s": "x"}') == Envelope()  # wrong types ignored


def test_received_key_survives_a_missing_or_malformed_attachment():
    assert decode_envelope(None, "a/b").key == "a/b"
    assert decode_envelope(b"not json", "a/b").key == "a/b"
    assert decode_envelope(encode_envelope("n", 1, 0), "a/b").key == "a/b"


# ------------------------------------------------------------ measurement time


def test_measurement_time_roundtrips_and_gives_the_producer_delay():
    env = decode_envelope(encode_envelope("lidar", 1, 2_000_000_000, stamp_ns=1_800_000_000))
    assert env.stamp_ns == 1_800_000_000
    assert env.measurement_delay_s() == 0.2


def test_measurement_time_is_only_on_the_wire_when_given():
    """Every message pays for the attachment, so an absent stamp costs no bytes."""
    assert "m" not in json.loads(encode_envelope("n", 1, 0))
    assert decode_envelope(encode_envelope("n", 1, 0)).stamp_ns is None
    assert decode_envelope(encode_envelope("n", 1, 0)).measurement_delay_s() is None


def test_a_malformed_measurement_time_is_dropped_not_fatal():
    for bad in (b'{"t": 5, "m": "x"}', b'{"t": 5, "m": 1.5}', b'{"t": 5, "m": true}'):
        env = decode_envelope(bad)
        assert env.stamp_ns is None
        assert env.ts_ns == 5


# ------------------------------------------------------------ HLC publish time


def test_the_hlc_timestamp_wins_over_the_attachment_t():
    env = decode_envelope(encode_envelope("n", 1, 111), hlc_ns=222)
    assert env.ts_ns == 222


def test_the_attachment_t_is_the_fallback_without_an_hlc_timestamp():
    """Services, timestamping-off senders and pre-0.3 senders all land here."""
    assert decode_envelope(encode_envelope("n", 1, 111), hlc_ns=None).ts_ns == 111


def test_a_plain_zenoh_publisher_still_gets_an_age_from_the_hlc():
    """No attachment at all — a foreign publisher — but zenoh stamped it."""
    for data in (None, b"not json", b"[1]"):
        assert decode_envelope(data, "a/b", hlc_ns=222) == Envelope(ts_ns=222, key="a/b")


def test_sample_time_ns_reads_the_hlc_and_degrades_without_one():
    stamped = SimpleNamespace(get_time_as_ntp64=lambda: SimpleNamespace(as_nanos=lambda: 42))
    assert sample_time_ns(stamped) == 42
    assert sample_time_ns(None) is None
    assert sample_time_ns(object()) is None  # unknown shape: degrade, don't crash
