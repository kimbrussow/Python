import array
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from audio_gate import VoiceGate, block_rms  # noqa: E402

SAMPLE_RATE = 16000
BLOCK_MS = 50
BLOCK_FRAMES = SAMPLE_RATE * BLOCK_MS // 1000


def block(amplitude: int) -> bytes:
    return array.array("h", [amplitude] * BLOCK_FRAMES).tobytes()


def make_gate(**kwargs) -> VoiceGate:
    return VoiceGate(SAMPLE_RATE, BLOCK_MS, threshold=1000, hangover_s=0.1, **kwargs)


def test_block_rms_matches_constant_amplitude():
    assert round(block_rms(block(2000))) == 2000
    assert block_rms(b"") == 0.0


def test_gate_stays_shut_on_silence():
    gate = make_gate()
    assert [gate.feed(block(10)) for _ in range(10)] == [[]] * 10
    assert not gate.open


def test_gate_opens_with_preroll_and_closes_after_hangover():
    gate = make_gate(preroll_s=0.1)
    for _ in range(5):
        gate.feed(block(10))

    opening = gate.feed(block(5000))
    assert gate.open
    assert len(opening) == 3  # two buffered pre-roll blocks plus the loud one

    assert gate.feed(block(5000)) == [block(5000)]

    quiet = block(10)
    assert gate.feed(quiet) == [quiet]  # hangover keeps the tail of the sentence
    assert gate.open
    assert gate.feed(quiet) == []
    assert not gate.open


def test_gate_reopens_for_a_second_utterance():
    gate = make_gate(preroll_s=0.0)
    gate.feed(block(5000))
    for _ in range(5):
        gate.feed(block(10))
    assert not gate.open
    assert gate.feed(block(5000)) == [block(5000)]
    assert gate.open
