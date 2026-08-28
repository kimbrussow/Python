import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from transcribe_mic import TurnRouter  # noqa: E402


class RecordingSink:
    def __init__(self):
        self.texts = []

    def emit(self, text):
        self.texts.append(text)


def test_router_without_wake_word_emits_everything():
    sink = RecordingSink()
    router = TurnRouter(None, None, [sink])
    router.final("Turn the heater on.")
    assert sink.texts == ["Turn the heater on."]


def test_router_stays_muted_until_wake_word():
    sink = RecordingSink()
    router = TurnRouter("hey pi", "goodbye", [sink])

    router.final("Just some background chatter.")
    assert sink.texts == []

    router.final("Hey Pi, what's the temperature?")
    assert sink.texts == ["what's the temperature?"]


def test_router_sleeps_on_sleep_word_and_drops_the_tail():
    sink = RecordingSink()
    router = TurnRouter("hey pi", "goodbye", [sink])
    router.final("Hey Pi, log this. Goodbye, ignore the rest.")
    assert sink.texts == ["log this."]
    assert not router.awake

    router.final("More chatter.")
    assert sink.texts == ["log this."]
