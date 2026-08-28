"""Energy-based voice activity gate.

AssemblyAI bills streaming per second the WebSocket stays open, so an always-on Pi
should only hold a session while somebody is actually talking. This gate looks at the
RMS level of each 16-bit mono block and reports whether the stream should be open,
keeping a short pre-roll buffer so the first syllable is not clipped when it opens.
"""

import array
import math
from collections import deque
from typing import Deque, List

DEFAULT_THRESHOLD = 350
DEFAULT_HANGOVER_S = 2.0
PREROLL_S = 0.4


def block_rms(block: bytes) -> float:
    """Root-mean-square amplitude of a 16-bit little-endian mono block (0..32767)."""
    samples = array.array("h")
    samples.frombytes(block[: len(block) - len(block) % 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


class VoiceGate:
    """Decides when a streaming session should be open based on input loudness."""

    def __init__(
        self,
        sample_rate: int,
        block_ms: int,
        threshold: float = DEFAULT_THRESHOLD,
        hangover_s: float = DEFAULT_HANGOVER_S,
        preroll_s: float = PREROLL_S,
    ):
        self.threshold = threshold
        self._block_s = block_ms / 1000
        self._hangover_blocks = max(1, int(hangover_s / self._block_s))
        self._preroll: Deque[bytes] = deque(maxlen=int(preroll_s / self._block_s))
        self._quiet_blocks = 0
        self.open = False
        self.last_rms = 0.0

    def feed(self, block: bytes) -> List[bytes]:
        """Consume one block; return the blocks to send (empty while the gate is shut).

        When the gate opens, the buffered pre-roll is returned ahead of the block that
        tripped it so the leading audio is not lost.
        """
        self.last_rms = block_rms(block)
        loud = self.last_rms >= self.threshold

        if loud:
            self._quiet_blocks = 0
            if not self.open:
                self.open = True
                pending = list(self._preroll) + [block]
                self._preroll.clear()
                return pending
            return [block]

        if self.open:
            self._quiet_blocks += 1
            if self._quiet_blocks >= self._hangover_blocks:
                self.open = False
                self._quiet_blocks = 0
                self._preroll.clear()
                return []
            return [block]

        self._preroll.append(block)
        return []


def calibrate_threshold(noise_rms: float, margin: float = 3.0) -> float:
    """Suggest a gate threshold from measured room noise."""
    return max(DEFAULT_THRESHOLD / 4, noise_rms * margin)
