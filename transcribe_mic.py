#!/usr/bin/env python3
"""Real-time speech-to-text from a USB microphone on a Raspberry Pi 5 using AssemblyAI.

Captures raw 16-bit PCM from the microphone with sounddevice (PortAudio) and streams
it to AssemblyAI's Universal-Streaming API, printing partial turns live and final
turns on their own line.

Optional extras: a local voice-activity gate that only holds the (billed) WebSocket
open while somebody is talking, a wake/sleep word, a webhook for final turns, and a
GPIO status LED.
"""

import argparse
import os
import queue
import signal
import sys
import threading
import time
import wave
from typing import Iterator, List, Optional

import sounddevice as sd
from assemblyai.streaming.v3 import (
    BeginEvent,
    Encoding,
    RealTimeError,
    RealTimeEvents,
    RealTimeParameters,
    RealTimeTranscriber,
    RealTimeTranscriberOptions,
    TerminationEvent,
    TurnEvent,
)

from audio_gate import DEFAULT_HANGOVER_S, DEFAULT_THRESHOLD, VoiceGate
from sinks import FileSink, StatusLed, WebhookSink

PREFERRED_SAMPLE_RATE = 16000
BLOCK_MS = 50

audio_queue: "queue.Queue[Optional[bytes]]" = queue.Queue()
stop_event = threading.Event()


def list_devices() -> None:
    print(sd.query_devices())


def resolve_device(device: Optional[str]) -> Optional[int]:
    if device is None:
        return None
    try:
        return int(device)
    except ValueError:
        pass
    matches = [
        index
        for index, info in enumerate(sd.query_devices())
        if device.lower() in info["name"].lower() and info["max_input_channels"] > 0
    ]
    if not matches:
        raise SystemExit(f"No input device matching {device!r}. Run with --list-devices.")
    return matches[0]


def pick_sample_rate(device: Optional[int]) -> int:
    """16 kHz keeps bandwidth low, but many USB mics only run at 44.1/48 kHz."""
    for rate in (PREFERRED_SAMPLE_RATE, 48000, 44100, 32000, 8000):
        try:
            sd.check_input_settings(device=device, channels=1, samplerate=rate, dtype="int16")
            return rate
        except Exception:
            continue
    raise SystemExit("Microphone does not support any usable sample rate.")


def audio_callback(indata, frames, time_info, status) -> None:
    if status:
        print(f"[audio] {status}", file=sys.stderr, flush=True)
    audio_queue.put(bytes(indata))


def mic_blocks() -> Iterator[bytes]:
    while not stop_event.is_set():
        block = audio_queue.get()
        if block is None:
            return
        yield block


def wav_blocks(path: str, block_ms: int) -> Iterator[bytes]:
    """Play a 16-bit mono WAV at real-time pace — smoke test without a microphone."""
    with wave.open(path, "rb") as wav:
        if wav.getsampwidth() != 2 or wav.getnchannels() != 1:
            raise SystemExit("WAV must be 16-bit mono PCM.")
        frames_per_block = int(wav.getframerate() * block_ms / 1000)
        while not stop_event.is_set():
            data = wav.readframes(frames_per_block)
            if not data:
                return
            yield data
            time.sleep(block_ms / 1000)


class TurnRouter:
    """Prints turns and forwards final ones to the configured sinks.

    With a wake word the router stays muted until it hears the phrase, and mutes again
    on the sleep word, so an always-listening Pi only records what it was asked to.
    """

    def __init__(self, wake_word: Optional[str], sleep_word: Optional[str], sinks: list):
        self._wake = wake_word.lower() if wake_word else None
        self._sleep = sleep_word.lower() if sleep_word else None
        self._sinks = sinks
        self.awake = self._wake is None
        self._partial_open = False

    def partial(self, text: str) -> None:
        if not self.awake:
            return
        print(f"\r\033[K… {text}", end="", flush=True)
        self._partial_open = True

    def final(self, text: str) -> None:
        lowered = text.lower()
        if not self.awake:
            index = lowered.find(self._wake)
            if index < 0:
                return
            self.awake = True
            self.note(f"[awake — heard {self._wake!r}]")
            text = text[index + len(self._wake) :].lstrip(" ,.")
            lowered = text.lower()

        going_to_sleep = self._sleep is not None and self._sleep in lowered
        if going_to_sleep:
            text = text[: lowered.find(self._sleep)].rstrip()

        if text:
            self._write(text)
            for sink in self._sinks:
                sink.emit(text)

        if going_to_sleep:
            self.awake = False
            self.note(f"[asleep — heard {self._sleep!r}]")

    def note(self, text: str) -> None:
        self._clear_partial()
        print(text, flush=True)

    def _write(self, text: str) -> None:
        self._clear_partial()
        print(text, flush=True)

    def _clear_partial(self) -> None:
        if self._partial_open:
            print("\r\033[K", end="")
            self._partial_open = False


class Session:
    """One AssemblyAI streaming connection, opened lazily and terminated cleanly."""

    def __init__(self, api_key: str, params: RealTimeParameters, router: TurnRouter, led: Optional[StatusLed]):
        self._api_key = api_key
        self._params = params
        self._router = router
        self._led = led
        self._client: Optional[RealTimeTranscriber] = None

    @property
    def open(self) -> bool:
        return self._client is not None

    def start(self) -> None:
        if self._client:
            return
        client = RealTimeTranscriber(
            RealTimeTranscriberOptions(terminate_timeout=10.0),
            api_key=self._api_key,
        )
        client.on(RealTimeEvents.Begin, self._on_begin)
        client.on(RealTimeEvents.Turn, self._on_turn)
        client.on(RealTimeEvents.Termination, self._on_terminated)
        client.on(RealTimeEvents.Error, self._on_error)
        client.connect(self._params)
        self._client = client
        if self._led:
            self._led.streaming()

    def send(self, chunks: List[bytes]) -> None:
        for chunk in chunks:
            self._client.stream(chunk)

    def stop(self) -> None:
        if not self._client:
            return
        client, self._client = self._client, None
        client.disconnect(terminate=True)
        if self._led:
            self._led.idle()

    def _on_begin(self, _client: RealTimeTranscriber, event: BeginEvent) -> None:
        self._router.note(f"[session {event.id} open]")

    def _on_turn(self, _client: RealTimeTranscriber, event: TurnEvent) -> None:
        if not event.transcript:
            return
        if event.end_of_turn:
            self._router.final(event.transcript)
        else:
            self._router.partial(event.transcript)

    def _on_terminated(self, _client: RealTimeTranscriber, event: TerminationEvent) -> None:
        self._router.note(f"[session closed — {event.audio_duration_seconds}s of audio]")

    def _on_error(self, _client: RealTimeTranscriber, error: RealTimeError) -> None:
        print(f"[error] {error}", file=sys.stderr, flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-devices", action="store_true", help="show input devices and exit")
    parser.add_argument("--device", help="input device index or name substring (e.g. 'USB')")
    parser.add_argument("--sample-rate", type=int, help="override the capture sample rate")
    parser.add_argument("--speech-model", default="universal-streaming-english")
    parser.add_argument("--language-code", default="en")
    parser.add_argument(
        "--keyterms",
        nargs="*",
        default=[],
        help="domain words to bias recognition, e.g. --keyterms Raspberry GPIO",
    )
    parser.add_argument("--save", help="append final transcripts to this file")
    parser.add_argument(
        "--wav", help="stream a 16-bit mono WAV instead of the mic (connectivity smoke test)"
    )
    parser.add_argument(
        "--vad",
        action="store_true",
        help="only open the (billed) streaming session while speech is detected",
    )
    parser.add_argument(
        "--vad-threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help="RMS level (0-32767) above which audio counts as speech",
    )
    parser.add_argument(
        "--vad-hangover",
        type=float,
        default=DEFAULT_HANGOVER_S,
        help="seconds of silence before the session is closed again",
    )
    parser.add_argument(
        "--meter",
        action="store_true",
        help="print the input RMS level once a second (use it to pick --vad-threshold)",
    )
    parser.add_argument("--wake-word", help="stay muted until this phrase is heard, e.g. 'hey pi'")
    parser.add_argument("--sleep-word", help="mute again when this phrase is heard, e.g. 'goodbye'")
    parser.add_argument("--webhook", help="POST each final turn as JSON to this URL")
    parser.add_argument("--led-pin", type=int, help="BCM pin of a status LED (needs gpiozero)")
    return parser.parse_args()


def run(args: argparse.Namespace, api_key: str) -> None:
    if args.wav:
        device = None
        with wave.open(args.wav, "rb") as wav:
            sample_rate = wav.getframerate()
    else:
        device = resolve_device(args.device)
        sample_rate = args.sample_rate or pick_sample_rate(device)

    sinks = []
    if args.save:
        sinks.append(FileSink(args.save))
    if args.webhook:
        sinks.append(WebhookSink(args.webhook))
    led = StatusLed(args.led_pin) if args.led_pin is not None else None
    if led:
        led.idle()

    router = TurnRouter(args.wake_word, args.sleep_word, sinks)
    params = RealTimeParameters(
        sample_rate=sample_rate,
        encoding=Encoding.pcm_s16le,
        speech_model=args.speech_model,
        language_codes=[args.language_code],
        format_turns=True,
        keyterms_prompt=args.keyterms or None,
    )
    session = Session(api_key, params, router, led)
    gate = (
        VoiceGate(sample_rate, BLOCK_MS, args.vad_threshold, args.vad_hangover) if args.vad else None
    )

    blocks = wav_blocks(args.wav, BLOCK_MS) if args.wav else mic_blocks()
    if not args.wav:
        stream = sd.RawInputStream(
            samplerate=sample_rate,
            blocksize=int(sample_rate * BLOCK_MS / 1000),
            device=device,
            channels=1,
            dtype="int16",
            callback=audio_callback,
        )
        stream.start()
    else:
        stream = None

    print(
        f"[listening at {sample_rate} Hz"
        + (" — voice-gated" if gate else "")
        + (f" — waiting for {args.wake_word!r}" if args.wake_word else "")
        + " — Ctrl+C to stop]",
        flush=True,
    )

    next_meter = time.monotonic()
    try:
        for block in blocks:
            chunks = gate.feed(block) if gate else [block]
            if chunks and not session.open:
                session.start()
            if chunks:
                session.send(chunks)
            if gate and not gate.open and session.open:
                session.stop()
            if args.meter and time.monotonic() >= next_meter:
                rms = gate.last_rms if gate else 0.0
                print(f"[meter] rms={rms:.0f}", file=sys.stderr, flush=True)
                next_meter = time.monotonic() + 1.0
    finally:
        session.stop()
        if stream:
            stream.stop()
            stream.close()
        for sink in sinks:
            sink.close()
        if led:
            led.close()


def main() -> None:
    args = parse_args()

    if args.list_devices:
        list_devices()
        return

    api_key = os.environ.get("ASSEMBLYAI_API_KEY")
    if not api_key:
        raise SystemExit("ASSEMBLYAI_API_KEY is not set.")

    signal.signal(signal.SIGINT, lambda *_: (stop_event.set(), audio_queue.put(None)))
    signal.signal(signal.SIGTERM, lambda *_: (stop_event.set(), audio_queue.put(None)))

    run(args, api_key)


if __name__ == "__main__":
    main()
