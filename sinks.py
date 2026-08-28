"""Destinations for finalized turns, plus the LED that shows what the Pi is doing."""

import json
import queue
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime
from typing import Optional


class FileSink:
    """Appends timestamped final turns to a log file."""

    def __init__(self, path: str):
        self._handle = open(path, "a", encoding="utf-8")  # noqa: SIM115

    def emit(self, text: str) -> None:
        self._handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


class WebhookSink:
    """POSTs final turns as JSON from a worker thread so the audio loop never blocks."""

    def __init__(self, url: str, timeout: float = 5.0):
        self._url = url
        self._timeout = timeout
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def emit(self, text: str) -> None:
        self._queue.put(text)

    def _run(self) -> None:
        while True:
            text = self._queue.get()
            if text is None:
                return
            payload = json.dumps(
                {"text": text, "timestamp": datetime.now().astimezone().isoformat()}
            ).encode()
            request = urllib.request.Request(
                self._url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self._timeout):
                    pass
            except (urllib.error.URLError, OSError) as error:
                print(f"[webhook] {error}", file=sys.stderr, flush=True)

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(timeout=self._timeout + 1)


class StatusLed:
    """Optional GPIO LED: on while a session is streaming, blinking while idle.

    Requires gpiozero (preinstalled on Raspberry Pi OS). Any failure degrades to a
    no-op so the transcriber still runs on machines without GPIO.
    """

    def __init__(self, pin: int):
        self._led = None
        try:
            from gpiozero import LED  # noqa: PLC0415 — optional Pi-only dependency

            self._led = LED(pin)
        except Exception as error:  # noqa: BLE001 — gpiozero raises many pin errors
            print(f"[led] disabled: {error}", file=sys.stderr, flush=True)

    def streaming(self) -> None:
        if self._led:
            self._led.on()

    def idle(self) -> None:
        if self._led:
            self._led.blink(on_time=0.1, off_time=2.0)

    def close(self) -> None:
        if self._led:
            self._led.close()
