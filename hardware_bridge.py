"""
Non-blocking USB-UART & Mock Hardware Bridge for Infineon PSOC™ Edge E84.

- In LIVE UART mode (e.g. SERIAL_PORT=COM5):
    Reads pyserial at 115200 baud strictly in a dedicated background `threading.Thread`
    and pushes JSON lines into FastAPI's asyncio.Queue via
    `loop.call_soon_threadsafe(queue.put_nowait, line)` so the event loop never blocks.
    Any UART line not starting with '{' is printed to console as `[E84 DEBUG] ...`.
    Text commands (`CMD:SIM_...\\n`) are transmitted back to the board over serial.

- In MOCK mode (SERIAL_PORT=MOCK):
    Runs an asynchronous generator emitting HMAC-SHA256 signed JSON telemetry packets
    every 1 second and supports demo commands:
        CMD:SIM_OCCUPIED
        CMD:SIM_FREE
        CMD:SIM_GHOST
        CMD:SIM_LOST_ITEM
        CMD:SIM_TAMPER
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from typing import Optional

from security import DEFAULT_SHARED_SECRET, build_signed_packet_line

logger = logging.getLogger("e84.bridge")


class HardwareBridge:
    """Unified non-blocking bridge for either PSOC™ Edge E84 USB-UART or Mock Simulator."""

    def __init__(
        self,
        serial_port: str,
        baudrate: int,
        queue: asyncio.Queue[str],
        loop: asyncio.AbstractEventLoop,
        room_id: str,
        dev_id: str = "pse84_eval",
        shared_secret: str = DEFAULT_SHARED_SECRET,
    ) -> None:
        self.serial_port = (serial_port or "MOCK").strip()
        self.baudrate = baudrate
        self.queue = queue
        self.loop = loop
        self.room_id = room_id
        self.dev_id = dev_id
        self.shared_secret = shared_secret

        self.is_mock: bool = self.serial_port.upper() == "MOCK"
        self.mode_label: str = "SIMULATOR MODE" if self.is_mock else f"LIVE E84 UART ({self.serial_port})"
        self.connected: bool = self.is_mock

        # Stop primitives
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._mock_task: Optional[asyncio.Task] = None

        # Serial handle & write lock (used only in real UART mode)
        self._serial = None
        self._serial_write_lock = threading.Lock()

        # Mock generator state
        self._mock_class_id: int = 1  # Start in OCCUPIED so live E84 telemetry is immediately visible
        self._mock_status: str = "OCCUPIED"
        self._mock_uptime_ms: int = 142000
        self._tamper_toggle: int = 0
        self._mock_wake_event: Optional[asyncio.Event] = None

    async def start(self) -> None:
        self._stop_event.clear()
        if self.is_mock:
            self._mock_wake_event = asyncio.Event()
            self._mock_task = asyncio.create_task(self._run_mock_loop(), name="e84-mock-generator")
            logger.info("Started E84 Mock Telemetry Generator (room=%s, dev=%s)", self.room_id, self.dev_id)
        else:
            self._thread = threading.Thread(
                target=self._run_serial_thread,
                name="e84-uart-reader",
                daemon=True,
            )
            self._thread.start()
            logger.info("Started E84 USB-UART thread on %s @ %d baud", self.serial_port, self.baudrate)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._mock_task is not None:
            self._mock_task.cancel()
            try:
                await self._mock_task
            except asyncio.CancelledError:
                pass
            self._mock_task = None

        if self._serial is not None:
            with self._serial_write_lock:
                try:
                    self._serial.close()
                except Exception:
                    pass
                self._serial = None

        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None

    def _enqueue_from_thread(self, line: str) -> None:
        """Safely deliver a telemetry line from the background serial thread to FastAPI's event loop."""
        if not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.queue.put_nowait, line)

    def _run_serial_thread(self) -> None:
        """Blocking pyserial reader isolated in a background threading.Thread."""
        try:
            import serial  # type: ignore
        except ImportError:
            logger.error("pyserial is not installed; cannot open %s", self.serial_port)
            self.connected = False
            return

        while not self._stop_event.is_set():
            ser = None
            try:
                ser = serial.Serial(
                    port=self.serial_port,
                    baudrate=self.baudrate,
                    timeout=0.5,
                    write_timeout=1.0,
                )
                with self._serial_write_lock:
                    self._serial = ser
                self.connected = True
                logger.info("Connected to PSOC Edge E84 UART on %s @ %d", self.serial_port, self.baudrate)

                while not self._stop_event.is_set():
                    raw_bytes = ser.readline()
                    if not raw_bytes:
                        continue
                    line = raw_bytes.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if not line.startswith("{"):
                        print(f"[E84 DEBUG] {line}", flush=True)
                        continue
                    self._enqueue_from_thread(line)
            except Exception as exc:
                self.connected = False
                if not self._stop_event.is_set():
                    logger.warning("UART error on %s: %s (retrying in 2s)", self.serial_port, exc)
                    self._stop_event.wait(2.0)
            finally:
                with self._serial_write_lock:
                    if self._serial is ser:
                        self._serial = None
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
                self.connected = False

    def _next_mock_line(self) -> str:
        self._mock_uptime_ms += 1000
        confidence = round(random.uniform(0.94, 0.99), 2)
        return build_signed_packet_line(
            uptime_ms=self._mock_uptime_ms,
            dev_id=self.dev_id,
            room_id=self.room_id,
            class_id=self._mock_class_id,
            status=self._mock_status,
            confidence=confidence,
            secret=self.shared_secret,
        )

    def _build_tamper_line(self) -> str:
        """
        Alternate between:
          - Forged HMAC-SHA256 signature attack
          - Anti-Replay attack (reusing an older uptime_ms with a valid HMAC signature)
        """
        self._tamper_toggle += 1
        if self._tamper_toggle % 2 == 1:
            # Forged signature attack (tampered payload/sig)
            forged_uptime = self._mock_uptime_ms + 500
            forged_sig = "deadbeef" * 8
            return build_signed_packet_line(
                uptime_ms=forged_uptime,
                dev_id=self.dev_id,
                room_id=self.room_id,
                class_id=0,
                status="EMPTY",
                confidence=0.99,
                secret=self.shared_secret,
                override_sig=forged_sig,
            )
        else:
            # Replay attack: valid signature, stale uptime_ms <= last_uptime_ms
            stale_uptime = max(0, self._mock_uptime_ms - 2000)
            return build_signed_packet_line(
                uptime_ms=stale_uptime,
                dev_id=self.dev_id,
                room_id=self.room_id,
                class_id=0,
                status="EMPTY",
                confidence=0.97,
                secret=self.shared_secret,
            )

    async def _run_mock_loop(self) -> None:
        # Emit an initial packet immediately on startup
        self.queue.put_nowait(self._next_mock_line())
        while not self._stop_event.is_set():
            assert self._mock_wake_event is not None
            self._mock_wake_event.clear()
            try:
                await asyncio.wait_for(self._mock_wake_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            self.queue.put_nowait(self._next_mock_line())

    async def send_command(self, cmd: str) -> dict:
        """
        Handle demo/control commands:
          - In MOCK mode: update simulator state or inject tampered packet immediately.
          - In LIVE UART mode: write `CMD:SIM_...\\n` back to PSOC Edge E84 over serial.
        """
        normalized = cmd.strip().upper()

        if not self.is_mock:
            payload = (normalized + "\n").encode("utf-8")

            def _write_serial() -> bool:
                with self._serial_write_lock:
                    if self._serial is None or not self._serial.is_open:
                        return False
                    self._serial.write(payload)
                    self._serial.flush()
                    return True

            sent = await asyncio.to_thread(_write_serial)
            if not sent:
                logger.warning("Failed to send UART command %s: serial port not open", normalized)
            else:
                logger.info("Sent UART command -> E84: %s", normalized)
            return {"sent": sent, "mode": "LIVE_UART", "command": normalized}

        # MOCK mode handling
        if normalized == "CMD:SIM_OCCUPIED":
            self._mock_class_id = 1
            self._mock_status = "OCCUPIED"
            if self._mock_wake_event:
                self._mock_wake_event.set()
        elif normalized in ("CMD:SIM_FREE", "CMD:SIM_GHOST"):
            self._mock_class_id = 0
            self._mock_status = "EMPTY"
            if self._mock_wake_event:
                self._mock_wake_event.set()
        elif normalized == "CMD:SIM_LOST_ITEM":
            self._mock_class_id = 2
            self._mock_status = "LOST_ITEM"
            if self._mock_wake_event:
                self._mock_wake_event.set()
        elif normalized == "CMD:SIM_TAMPER":
            tamper_line = self._build_tamper_line()
            self.queue.put_nowait(tamper_line)
        else:
            return {"sent": False, "mode": "MOCK", "command": normalized, "error": "Unknown command"}

        return {"sent": True, "mode": "MOCK", "command": normalized, "ts": time.time()}
