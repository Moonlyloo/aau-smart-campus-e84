"""
AAU Campus Compile — Infineon PSOC™ Edge E84 Smart Campus Room Assistant Backend.

Serves the existing offline Leaflet campus map (`output/map/`) and overlays real-time,
HMAC-SHA256 verified occupancy, Ghost-Booking Soft Release, HVAC Eco-Trigger, and
privacy-preserving Lost Item telemetry over WebSockets (`/ws`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from hardware_bridge import HardwareBridge
from security import DEFAULT_SHARED_SECRET, TelemetryPacket, TelemetrySecurityVerifier

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("e84.server")

# --- Configuration ---
BASE_DIR = Path(__file__).resolve().parent
MAP_DIR = BASE_DIR / "output" / "map"

SHARED_SECRET = os.getenv("SHARED_SECRET", DEFAULT_SHARED_SECRET)
DEMO_ROOM_ID = os.getenv("DEMO_ROOM_ID", "Z.1.17").strip() or "Z.1.17"
DEMO_ROOM_NAME = os.getenv("DEMO_ROOM_NAME", "Hörsaal 1 (Zentraltrakt, 1. OG)").strip()
DEMO_DEVICE_ID = os.getenv("DEMO_DEVICE_ID", "pse84_eval").strip() or "pse84_eval"
SERIAL_PORT = os.getenv("SERIAL_PORT", "MOCK").strip() or "MOCK"
SERIAL_BAUD = int(os.getenv("SERIAL_BAUD", "115200"))

GHOST_EMPTY_THRESHOLD_SEC = float(os.getenv("GHOST_EMPTY_THRESHOLD_SEC", "8"))
SOFT_RELEASE_COUNTDOWN_SEC = float(os.getenv("SOFT_RELEASE_COUNTDOWN_SEC", "10"))
HVAC_ECO_THRESHOLD_SEC = float(os.getenv("HVAC_ECO_THRESHOLD_SEC", "10"))
# ~4.32 kW lecture-hall HVAC setback = 0.0012 kWh/sec
HVAC_ECO_KWH_PER_SEC = float(os.getenv("HVAC_ECO_KWH_PER_SEC", "0.0012"))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


async def send_telegram_alert(text: str) -> None:
    """Offline-resilient Telegram notification sender (2s timeout, never raises)."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
    }
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code >= 400:
                logger.warning("Telegram API returned HTTP %s: %s", resp.status_code, resp.text[:120])
    except Exception as exc:
        logger.warning("Telegram alert skipped (offline/firewall): %s", exc)


class RoomStateMachine:
    """Smart Campus Room Assistant state machine for DEMO_ROOM_ID."""

    def __init__(
        self,
        room_id: str,
        room_name: str,
        dev_id: str,
        ghost_threshold_sec: float = GHOST_EMPTY_THRESHOLD_SEC,
        soft_release_countdown_sec: float = SOFT_RELEASE_COUNTDOWN_SEC,
        hvac_eco_threshold_sec: float = HVAC_ECO_THRESHOLD_SEC,
    ) -> None:
        self.room_id = room_id
        self.room_name = room_name
        self.dev_id = dev_id

        self.ghost_threshold_sec = ghost_threshold_sec
        self.soft_release_countdown_sec = soft_release_countdown_sec
        self.hvac_eco_threshold_sec = hvac_eco_threshold_sec

        # Latest verified sensor telemetry
        self.raw_class_id: int = 1
        self.raw_status: str = "OCCUPIED"
        self.confidence: float = 0.98
        self.last_uptime_ms: int = 0
        self.last_sig_prefix: str = ""
        self.last_packet_at: Optional[float] = None

        # Business logic state
        self.is_booked: bool = False
        self.effective_status: str = "OCCUPIED"
        self.lost_item_active: bool = False
        self.hvac_mode: str = "NORMAL"
        self.saved_kwh: float = 0.0

        # Timers (monotonic seconds)
        self.empty_since: Optional[float] = None
        self.pending_release_since: Optional[float] = None
        self.free_since: Optional[float] = None
        self.last_eco_tick_at: Optional[float] = None

        # Notification guards & stats
        self._pending_notified: bool = False
        self._eco_notified: bool = False
        self.booking_confirmed_count: int = 0
        self.soft_releases_count: int = 0

    @property
    def student_status(self) -> str:
        """Privacy-preserving status: LOST_ITEM is strictly hidden from Student View."""
        if self.effective_status == "LOST_ITEM" or self.lost_item_active:
            return "OCCUPIED" if self.is_booked else "FREE"
        return self.effective_status

    def _make_event(
        self,
        kind: str,
        title: str,
        message: str,
        severity: str = "info",
        facility_only: bool = False,
        actionable: bool = False,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ev: Dict[str, Any] = {
            "id": f"ev-{int(time.time() * 1000)}-{kind}",
            "ts": utc_iso_now(),
            "kind": kind,
            "title": title,
            "message": message,
            "severity": severity,
            "facility_only": facility_only,
            "actionable": actionable,
        }
        if extra:
            ev.update(extra)
        return ev

    def prepare_for_command(self, cmd: str, now: float) -> List[Dict[str, Any]]:
        """Update booking/state flags when an operator triggers a demo command."""
        events: List[Dict[str, Any]] = []
        norm = cmd.strip().upper()
        if norm == "CMD:SIM_GHOST":
            self.is_booked = True
            self.lost_item_active = False
            self.empty_since = now
            self.pending_release_since = None
            self._pending_notified = False
            self.free_since = None
            self.hvac_mode = "NORMAL"
            self.last_eco_tick_at = None
            self._eco_notified = False
            self.effective_status = "GHOST_BOOKING"
            events.append(
                self._make_event(
                    kind="INFO",
                    title="Ghost Booking Active",
                    message=(
                        f"{self.room_id} is booked (is_booked=True), watching EMPTY stream "
                        f"({int(self.ghost_threshold_sec)}s threshold)."
                    ),
                    severity="warn",
                )
            )
        elif norm == "CMD:SIM_FREE":
            self.is_booked = False
            self.lost_item_active = False
            self.empty_since = None
            self.pending_release_since = None
            self._pending_notified = False
            self.effective_status = "FREE"
            if self.free_since is None:
                self.free_since = now
            events.append(
                self._make_event(
                    kind="INFO",
                    title="Room Set Free",
                    message=f"Booking cleared for {self.room_id}. Room is FREE (HVAC Eco in {int(self.hvac_eco_threshold_sec)}s).",
                    severity="success",
                )
            )
        elif norm == "CMD:SIM_OCCUPIED":
            self.lost_item_active = False
            self.empty_since = None
            self.pending_release_since = None
            self._pending_notified = False
            self.free_since = None
            self.hvac_mode = "NORMAL"
            self.last_eco_tick_at = None
            self._eco_notified = False
        return events

    def apply_verified_packet(
        self,
        pkt: TelemetryPacket,
        now: float,
    ) -> tuple[List[Dict[str, Any]], List[str]]:
        """Apply a cryptographically verified packet to the room state machine."""
        events: List[Dict[str, Any]] = []
        telegram_msgs: List[str] = []

        # Allow packets addressed to DEMO_ROOM_ID (or literal placeholder "DEMO_ROOM_ID" from firmware)
        if pkt.room_id not in (self.room_id, "DEMO_ROOM_ID"):
            return events, telegram_msgs

        prev_effective = self.effective_status
        prev_raw = self.raw_status

        self.dev_id = pkt.dev_id
        self.raw_class_id = pkt.class_id
        self.raw_status = pkt.status
        self.confidence = pkt.confidence
        self.last_uptime_ms = pkt.uptime_ms
        self.last_sig_prefix = pkt.sig[:12]
        self.last_packet_at = now

        if pkt.class_id == 1:  # OCCUPIED
            self.effective_status = "OCCUPIED"
            self.lost_item_active = False
            self.empty_since = None
            self.pending_release_since = None
            self._pending_notified = False
            self.free_since = None
            self.hvac_mode = "NORMAL"
            self.last_eco_tick_at = None
            self._eco_notified = False

            if prev_effective != "OCCUPIED":
                events.append(
                    self._make_event(
                        kind="STATE_CHANGE",
                        title="Room Occupied",
                        message=f"{self.room_id} occupied (conf {pkt.confidence:.0%}). Timers reset, HVAC NORMAL.",
                        severity="info",
                    )
                )

        elif pkt.class_id == 2:  # LOST_ITEM
            was_lost = self.lost_item_active
            self.lost_item_active = True
            self.effective_status = "LOST_ITEM"
            self.empty_since = None
            self.pending_release_since = None
            self._pending_notified = False
            self.free_since = None
            self.hvac_mode = "NORMAL"
            self.last_eco_tick_at = None
            self._eco_notified = False

            if not was_lost:
                msg = (
                    f"Unattended item detected in {self.room_id} "
                    f"(Ethos-U55 conf {pkt.confidence:.0%}). Security / Portier notified."
                )
                events.append(
                    self._make_event(
                        kind="LOST_ITEM",
                        title="Lost Item Alert (Security Only)",
                        message=msg,
                        severity="alert",
                        facility_only=True,
                        actionable=True,
                    )
                )
                telegram_msgs.append(f"[AAU Security / Portier] {msg}")

        else:  # class_id == 0 -> EMPTY
            self.lost_item_active = False
            if self.is_booked:
                self.free_since = None
                self.hvac_mode = "NORMAL"
                self.last_eco_tick_at = None
                self._eco_notified = False
                if self.empty_since is None:
                    self.empty_since = now
            else:
                self.empty_since = None
                self.pending_release_since = None
                self._pending_notified = False
                self.effective_status = "FREE"
                if self.free_since is None:
                    self.free_since = now

            t_events, t_tg = self.tick(now)
            events.extend(t_events)
            telegram_msgs.extend(t_tg)

        if prev_raw != pkt.status:
            events.append(
                self._make_event(
                    kind="HMAC_OK",
                    title="HMAC-SHA256 Verified",
                    message=f"{pkt.dev_id} -> {pkt.status} ({pkt.confidence:.0%}) · uptime {pkt.uptime_ms}ms · sig {pkt.sig[:10]}…",
                    severity="success",
                    facility_only=(pkt.class_id == 2),
                )
            )

        return events, telegram_msgs

    def tick(self, now: float) -> tuple[List[Dict[str, Any]], List[str]]:
        """Advance time-dependent transitions (Ghost Booking -> Soft Release, HVAC Eco)."""
        events: List[Dict[str, Any]] = []
        telegram_msgs: List[str] = []

        if self.raw_status != "EMPTY":
            return events, telegram_msgs

        if self.is_booked:
            if self.empty_since is None:
                self.empty_since = now
            empty_elapsed = now - self.empty_since

            if self.pending_release_since is not None:
                pending_elapsed = now - self.pending_release_since
                if pending_elapsed >= self.soft_release_countdown_sec:
                    # Execute Soft Release
                    self.is_booked = False
                    self.pending_release_since = None
                    self._pending_notified = False
                    self.empty_since = None
                    self.effective_status = "FREE"
                    self.free_since = now
                    self.soft_releases_count += 1

                    msg = (
                        f"Soft Release executed: {self.room_id} had no confirmation within "
                        f"{int(self.soft_release_countdown_sec)}s -> room is now FREE."
                    )
                    events.append(
                        self._make_event(
                            kind="SOFT_RELEASE",
                            title="Soft Release Executed",
                            message=msg,
                            severity="success",
                        )
                    )
                    telegram_msgs.append(f"[AAU Smart Campus] {msg}")
                else:
                    self.effective_status = "PENDING_RELEASE"
            else:
                if empty_elapsed > self.ghost_threshold_sec:
                    self.pending_release_since = now
                    self.effective_status = "PENDING_RELEASE"
                    if not self._pending_notified:
                        self._pending_notified = True
                        msg = (
                            f"Аудитория {self.room_id} пустует. "
                            f"Подтвердите бронь ({int(self.soft_release_countdown_sec)}с), иначе она освободится."
                        )
                        events.append(
                            self._make_event(
                                kind="PENDING_RELEASE",
                                title="Ghost Booking — Confirm Now",
                                message=msg,
                                severity="warn",
                                actionable=True,
                            )
                        )
                        telegram_msgs.append(f"[AAU Smart Campus] {msg}")
                else:
                    self.effective_status = "GHOST_BOOKING"
        else:
            self.effective_status = "FREE"
            if self.free_since is None:
                self.free_since = now
            free_elapsed = now - self.free_since

            if free_elapsed > self.hvac_eco_threshold_sec:
                if self.hvac_mode != "ECO":
                    self.hvac_mode = "ECO"
                    self.last_eco_tick_at = now
                    if not self._eco_notified:
                        self._eco_notified = True
                        events.append(
                            self._make_event(
                                kind="HVAC_ECO",
                                title="HVAC Eco-Trigger Active",
                                message=(
                                    f"{self.room_id} FREE > {int(self.hvac_eco_threshold_sec)}s -> "
                                    f"HVAC switched to ECO mode (saving energy)."
                                ),
                                severity="success",
                                facility_only=True,
                            )
                        )
                else:
                    dt = max(0.0, now - (self.last_eco_tick_at or now))
                    self.last_eco_tick_at = now
                    self.saved_kwh += dt * HVAC_ECO_KWH_PER_SEC
            else:
                self.hvac_mode = "NORMAL"
                self.last_eco_tick_at = None

        return events, telegram_msgs

    def confirm_booking(self, now: float) -> tuple[Dict[str, Any], Optional[str]]:
        """Confirm an active booking during Ghost Booking / Pending Release (protects quiet exams)."""
        self.is_booked = True
        self.pending_release_since = None
        self._pending_notified = False
        self.empty_since = now
        self.free_since = None
        self.hvac_mode = "NORMAL"
        self.last_eco_tick_at = None
        self._eco_notified = False
        self.booking_confirmed_count += 1
        if self.raw_status == "EMPTY":
            self.effective_status = "GHOST_BOOKING"

        msg = f"Booking confirmed for {self.room_id}! Soft-release timer reset; room remains reserved."
        ev = self._make_event(
            kind="BOOKING_CONFIRMED",
            title="Booking Confirmed",
            message=msg,
            severity="success",
        )
        return ev, f"[AAU Smart Campus] {msg}"

    def mark_item_collected(self, now: float) -> Dict[str, Any]:
        """Mark unattended item collected by Facility / Portier."""
        self.lost_item_active = False
        self.raw_class_id = 0
        self.raw_status = "EMPTY"
        self.is_booked = False
        self.empty_since = None
        self.pending_release_since = None
        self._pending_notified = False
        self.effective_status = "FREE"
        self.free_since = now

        return self._make_event(
            kind="ITEM_COLLECTED",
            title="Lost Item Collected",
            message=f"Portier / Security marked lost item in {self.room_id} as collected.",
            severity="success",
            facility_only=True,
        )

    def to_dict(
        self,
        now: float,
        verifier: TelemetrySecurityVerifier,
        bridge: Optional[HardwareBridge],
    ) -> Dict[str, Any]:
        empty_elapsed = round(max(0.0, now - self.empty_since), 1) if self.empty_since is not None else 0.0
        free_elapsed = round(max(0.0, now - self.free_since), 1) if self.free_since is not None else 0.0
        pending_remaining = 0
        if self.pending_release_since is not None:
            pending_remaining = max(
                0,
                math.ceil(self.soft_release_countdown_sec - (now - self.pending_release_since)),
            )

        return {
            "room_id": self.room_id,
            "room_name": self.room_name,
            "dev_id": self.dev_id,
            "raw_class_id": self.raw_class_id,
            "raw_status": self.raw_status,
            "confidence": round(self.confidence, 2),
            "last_uptime_ms": self.last_uptime_ms,
            "last_sig_prefix": self.last_sig_prefix,
            "is_booked": self.is_booked,
            "effective_status": self.effective_status,
            "student_status": self.student_status,
            "lost_item_active": self.lost_item_active,
            "hvac_mode": self.hvac_mode,
            "saved_kwh": round(self.saved_kwh, 4),
            "empty_elapsed_sec": empty_elapsed,
            "ghost_threshold_sec": self.ghost_threshold_sec,
            "pending_release_remaining_sec": pending_remaining,
            "soft_release_countdown_sec": self.soft_release_countdown_sec,
            "free_elapsed_sec": free_elapsed,
            "hvac_eco_threshold_sec": self.hvac_eco_threshold_sec,
            "booking_confirmed_count": self.booking_confirmed_count,
            "soft_releases_count": self.soft_releases_count,
            "verified_packets": verifier.verified_count,
            "blocked_packets": verifier.blocked_count,
            "hardware_mode": bridge.mode_label if bridge else "SIMULATOR MODE",
            "is_mock": bridge.is_mock if bridge else True,
            "serial_port": bridge.serial_port if bridge else SERIAL_PORT,
            "hardware_connected": bridge.connected if bridge else False,
            "server_time": utc_iso_now(),
        }


class ConnectionManager:
    """Broadcasts live telemetry & security alerts to connected Leaflet clients."""

    def __init__(self) -> None:
        self.active: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.active.discard(ws)

    async def broadcast(self, payload: Dict[str, Any]) -> None:
        if not self.active:
            return
        text = json.dumps(payload, ensure_ascii=False)
        stale: List[WebSocket] = []
        for ws in list(self.active):
            try:
                await ws.send_text(text)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.active.discard(ws)


# --- Global Runtime Singletons ---
verifier = TelemetrySecurityVerifier(shared_secret=SHARED_SECRET)
room_sm = RoomStateMachine(
    room_id=DEMO_ROOM_ID,
    room_name=DEMO_ROOM_NAME,
    dev_id=DEMO_DEVICE_ID,
)
ws_manager = ConnectionManager()
feed_history: Deque[Dict[str, Any]] = deque(maxlen=40)
telemetry_queue: Optional[asyncio.Queue[str]] = None
hardware_bridge: Optional[HardwareBridge] = None
_bg_tasks: List[asyncio.Task] = []


def _record_event(ev: Dict[str, Any]) -> None:
    feed_history.appendleft(ev)


async def _emit_events_and_state(
    events: List[Dict[str, Any]],
    telegram_msgs: Optional[List[str]] = None,
) -> None:
    now = time.monotonic()
    state = room_sm.to_dict(now, verifier, hardware_bridge)

    for ev in events:
        _record_event(ev)
        await ws_manager.broadcast({"type": "NOTIFICATION", "event": ev, "state": state})

    await ws_manager.broadcast({"type": "STATE_UPDATE", "state": state})

    if telegram_msgs:
        for msg in telegram_msgs:
            asyncio.create_task(send_telegram_alert(msg))


async def process_raw_telemetry_line(
    line: str,
    *,
    force_log_hmac: bool = False,
    sync_mock_on_accept: bool = False,
) -> Dict[str, Any]:
    """Verify a JSON telemetry line via security.py and apply it to the state machine."""
    now = time.monotonic()
    result = verifier.verify_line(line)

    if not result.ok or result.packet is None:
        alert_event = {
            "id": f"sec-{int(time.time() * 1000)}",
            "ts": utc_iso_now(),
            "kind": "SECURITY_ALERT",
            "error_code": result.error_code or "SECURITY_ERROR",
            "title": (
                "Replay Attack Blocked"
                if result.error_code == "REPLAY_BLOCKED"
                else "TAMPER BLOCKED"
            ),
            "message": result.reason or "Invalid telemetry packet rejected",
            "severity": "danger",
            "facility_only": False,
            "actionable": False,
            "raw_preview": (result.raw or "")[:96],
        }
        _record_event(alert_event)
        state = room_sm.to_dict(now, verifier, hardware_bridge)
        logger.warning("SECURITY_ALERT [%s]: %s", result.error_code, result.reason)
        await ws_manager.broadcast(
            {
                "type": "SECURITY_ALERT",
                "event": alert_event,
                "state": state,
            }
        )
        return {"accepted": False, "error_code": result.error_code, "reason": result.reason, "state": state}

    # Verified packet -> apply to state machine
    events, tg_msgs = room_sm.apply_verified_packet(result.packet, now)

    # Keep local mock generator aligned with manually ingested Velxio board packets so it doesn't overwrite state 1s later
    if sync_mock_on_accept and hardware_bridge is not None and hardware_bridge.is_mock:
        hardware_bridge._mock_class_id = result.packet.class_id
        hardware_bridge._mock_status = result.packet.status

    # Periodic HMAC OK heartbeat entry in feed (first verified packet, every 15th, or on explicit ingest)
    if force_log_hmac or verifier.verified_count == 1 or verifier.verified_count % 15 == 0:
        events.append(
            {
                "id": f"hmac-{int(time.time() * 1000)}",
                "ts": utc_iso_now(),
                "kind": "HMAC_OK",
                "title": f"HMAC OK (#{verifier.verified_count})",
                "message": (
                    f"{result.packet.dev_id} -> {result.packet.status} ({result.packet.confidence:.0%}) · "
                    f"uptime {result.packet.uptime_ms}ms · sig {result.packet.sig[:12]}…"
                ),
                "severity": "success",
                "facility_only": (result.packet.class_id == 2),
                "actionable": False,
            }
        )

    await _emit_events_and_state(events, tg_msgs)
    return {
        "accepted": True,
        "packet": result.packet,
        "state": room_sm.to_dict(now, verifier, hardware_bridge),
    }


async def _telemetry_consumer_loop(queue: asyncio.Queue[str]) -> None:
    while True:
        line = await queue.get()
        try:
            await process_raw_telemetry_line(line)
        except Exception as exc:
            logger.exception("Error processing telemetry line: %s", exc)
        finally:
            queue.task_done()


async def _state_ticker_loop() -> None:
    """0.5s ticker for smooth Soft-Release countdowns and HVAC Eco kWh accumulation."""
    while True:
        await asyncio.sleep(0.5)
        try:
            now = time.monotonic()
            events, tg_msgs = room_sm.tick(now)
            if events or room_sm.effective_status in ("GHOST_BOOKING", "PENDING_RELEASE") or room_sm.hvac_mode == "ECO":
                await _emit_events_and_state(events, tg_msgs)
        except Exception as exc:
            logger.exception("Error in state ticker: %s", exc)


async def handle_command_action(cmd: str) -> Dict[str, Any]:
    norm = cmd.strip().upper()
    allowed = {
        "CMD:SIM_OCCUPIED",
        "CMD:SIM_FREE",
        "CMD:SIM_GHOST",
        "CMD:SIM_LOST_ITEM",
        "CMD:SIM_TAMPER",
    }
    if norm not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported command: {cmd}")

    now = time.monotonic()
    pre_events = room_sm.prepare_for_command(norm, now)
    if pre_events:
        await _emit_events_and_state(pre_events)

    bridge_res = {"sent": False}
    if hardware_bridge is not None:
        bridge_res = await hardware_bridge.send_command(norm)

    return {
        "ok": True,
        "command": norm,
        "bridge": bridge_res,
        "state": room_sm.to_dict(time.monotonic(), verifier, hardware_bridge),
    }


async def handle_confirm_booking_action() -> Dict[str, Any]:
    now = time.monotonic()
    ev, tg_msg = room_sm.confirm_booking(now)
    await _emit_events_and_state([ev], [tg_msg] if tg_msg else None)
    return {
        "ok": True,
        "state": room_sm.to_dict(time.monotonic(), verifier, hardware_bridge),
    }


async def handle_collect_item_action() -> Dict[str, Any]:
    now = time.monotonic()
    ev = room_sm.mark_item_collected(now)
    if hardware_bridge is not None:
        await hardware_bridge.send_command("CMD:SIM_FREE")
    await _emit_events_and_state([ev])
    return {
        "ok": True,
        "state": room_sm.to_dict(time.monotonic(), verifier, hardware_bridge),
    }


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global telemetry_queue, hardware_bridge
    loop = asyncio.get_running_loop()
    telemetry_queue = asyncio.Queue(maxsize=500)
    hardware_bridge = HardwareBridge(
        serial_port=SERIAL_PORT,
        baudrate=SERIAL_BAUD,
        queue=telemetry_queue,
        loop=loop,
        room_id=DEMO_ROOM_ID,
        dev_id=DEMO_DEVICE_ID,
        shared_secret=SHARED_SECRET,
    )

    consumer_task = asyncio.create_task(_telemetry_consumer_loop(telemetry_queue), name="e84-consumer")
    ticker_task = asyncio.create_task(_state_ticker_loop(), name="e84-ticker")
    _bg_tasks.extend([consumer_task, ticker_task])

    await hardware_bridge.start()
    logger.info(
        "AAU Smart Campus Room Assistant ready | room=%s | mode=%s | map=%s",
        DEMO_ROOM_ID,
        hardware_bridge.mode_label,
        MAP_DIR,
    )
    try:
        yield
    finally:
        if hardware_bridge is not None:
            await hardware_bridge.stop()
        for task in _bg_tasks:
            task.cancel()
        await asyncio.gather(*_bg_tasks, return_exceptions=True)
        _bg_tasks.clear()


app = FastAPI(
    title="AAU Smart Campus Room Assistant (Infineon PSOC™ Edge E84)",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    allow_private_network=True,
)


@app.middleware("http")
async def add_private_network_access_header(request: Request, call_next):
    """Allow Chrome Private Network Access preflight & requests from https://velxio.dev to localhost."""
    response = await call_next(request)
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


class CommandRequest(BaseModel):
    cmd: str


class RawTelemetryRequest(BaseModel):
    raw: str
    sig: str


@app.get("/api/health")
async def api_health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "room_id": DEMO_ROOM_ID,
        "hardware_mode": hardware_bridge.mode_label if hardware_bridge else "INIT",
        "verified_packets": verifier.verified_count,
        "blocked_packets": verifier.blocked_count,
    }


@app.get("/api/state")
async def api_state() -> Dict[str, Any]:
    return {
        "state": room_sm.to_dict(time.monotonic(), verifier, hardware_bridge),
        "feed": list(feed_history),
    }


@app.post("/api/command")
async def api_command(req: CommandRequest) -> Dict[str, Any]:
    return await handle_command_action(req.cmd)


@app.post("/api/confirm-booking")
async def api_confirm_booking() -> Dict[str, Any]:
    return await handle_confirm_booking_action()


@app.post("/api/collect-item")
async def api_collect_item() -> Dict[str, Any]:
    return await handle_collect_item_action()


@app.post("/api/telemetry")
async def api_telemetry(req: RawTelemetryRequest) -> Dict[str, Any]:
    """Optional HTTP endpoint to inject a raw signed telemetry frame through security.py."""
    line = json.dumps({"raw": req.raw, "sig": req.sig}, separators=(",", ":"))
    res = await process_raw_telemetry_line(line)
    return {k: v for k, v in res.items() if k != "packet"}


@app.post("/api/ingest-packet")
async def api_ingest_packet(req: RawTelemetryRequest) -> Dict[str, Any]:
    """
    Ingest a signed JSON telemetry packet from Velxio Serial Monitor or external board:
      {"raw": "23810,xiao_s3_edge,Z.1.17,2,LOST_ITEM,0.95", "sig": "<hmac-sha256>"}

    - Verifies HMAC-SHA256 & per-dev_id anti-replay via security.py (SHARED_SECRET).
    - Because security.py tracks last_uptime_ms independently per dev_id, the first packet
      from dev_id='xiao_s3_edge' is never blocked by pse84_eval's higher uptime_ms.
    """
    line = json.dumps({"raw": req.raw, "sig": req.sig}, separators=(",", ":"))
    res = await process_raw_telemetry_line(
        line,
        force_log_hmac=True,
        sync_mock_on_accept=True,
    )
    if not res.get("accepted"):
        err_code = res.get("error_code") or "HMAC_INVALID"
        api_error = "REPLAY_BLOCKED" if err_code == "REPLAY_BLOCKED" else "HMAC_INVALID"
        return {
            "ok": False,
            "error": api_error,
            "detail": res.get("reason", "Signature verification failed"),
        }

    pkt: TelemetryPacket = res["packet"]
    return {
        "ok": True,
        "status": pkt.status,
        "effective_status": res["state"]["effective_status"],
        "dev_id": pkt.dev_id,
        "room_id": pkt.room_id,
        "verified_packets": verifier.verified_count,
    }


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws_manager.connect(ws)
    try:
        # Send immediate snapshot on connect
        await ws.send_text(
            json.dumps(
                {
                    "type": "STATE_SNAPSHOT",
                    "state": room_sm.to_dict(time.monotonic(), verifier, hardware_bridge),
                    "feed": list(feed_history),
                },
                ensure_ascii=False,
            )
        )
        while True:
            raw_msg = await ws.receive_text()
            try:
                msg = json.loads(raw_msg)
            except json.JSONDecodeError:
                continue
            action = (msg.get("action") or "").upper()
            if action == "COMMAND" and msg.get("cmd"):
                try:
                    await handle_command_action(str(msg["cmd"]))
                except HTTPException as exc:
                    await ws.send_text(json.dumps({"type": "ERROR", "detail": exc.detail}))
            elif action == "CONFIRM_BOOKING":
                await handle_confirm_booking_action()
            elif action == "MARK_ITEM_COLLECTED":
                await handle_collect_item_action()
            elif action == "PING":
                await ws.send_text(json.dumps({"type": "PONG", "ts": utc_iso_now()}))
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


# Serve existing offline map directory at root (keeps assets/ and data/ relative paths intact)
@app.get("/")
async def serve_map_index() -> FileResponse:
    return FileResponse(MAP_DIR / "index.html")


if MAP_DIR.exists():
    app.mount("/", StaticFiles(directory=str(MAP_DIR), html=True), name="campus-map")
