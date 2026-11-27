"""
Cryptographic telemetry verification & anti-replay protection for Infineon PSOC™ Edge E84.

Packet contract (single JSON line terminated by '\n'):
    {
        "raw": "142850,pse84_eval,Z.1.17,0,EMPTY,0.98",
        "sig": "<hex HMAC-SHA256 of exact raw string>"
    }

Fields inside `raw` (comma-separated):
    uptime_ms,dev_id,room_id,class_id,status,confidence

Ethos-U55 NPU classes:
    0 = EMPTY
    1 = OCCUPIED
    2 = LOST_ITEM
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Dict, Optional

DEFAULT_SHARED_SECRET = "infineon-e84-hackathon-secret"

CLASS_ID_TO_STATUS: Dict[int, str] = {
    0: "EMPTY",
    1: "OCCUPIED",
    2: "LOST_ITEM",
}


@dataclass(frozen=True)
class TelemetryPacket:
    uptime_ms: int
    dev_id: str
    room_id: str
    class_id: int
    status: str
    confidence: float
    raw: str
    sig: str


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    packet: Optional[TelemetryPacket] = None
    error_code: Optional[str] = None
    reason: Optional[str] = None
    dev_id: Optional[str] = None
    uptime_ms: Optional[int] = None
    last_uptime_ms: Optional[int] = None
    raw: Optional[str] = None


def compute_hmac_hex(raw: str, secret: str) -> str:
    """Compute lowercase hex HMAC-SHA256 strictly over the exact raw telemetry string."""
    return hmac.new(
        secret.encode("utf-8"),
        raw.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def build_raw_payload(
    uptime_ms: int,
    dev_id: str,
    room_id: str,
    class_id: int,
    status: str,
    confidence: float,
) -> str:
    """Format the canonical CSV raw telemetry string."""
    return f"{uptime_ms},{dev_id},{room_id},{class_id},{status},{confidence:.2f}"


def build_signed_packet_line(
    uptime_ms: int,
    dev_id: str,
    room_id: str,
    class_id: int,
    status: str,
    confidence: float,
    secret: str = DEFAULT_SHARED_SECRET,
    override_sig: Optional[str] = None,
) -> str:
    """Create a signed JSON line matching the PSOC Edge E84 UART protocol."""
    raw = build_raw_payload(uptime_ms, dev_id, room_id, class_id, status, confidence)
    sig = override_sig if override_sig is not None else compute_hmac_hex(raw, secret)
    return json.dumps({"raw": raw, "sig": sig}, separators=(",", ":"))


class TelemetrySecurityVerifier:
    """Stateful HMAC-SHA256 & monotonic uptime_ms anti-replay verifier."""

    def __init__(self, shared_secret: Optional[str] = None) -> None:
        self.shared_secret: str = (
            shared_secret
            if shared_secret is not None
            else os.getenv("SHARED_SECRET", DEFAULT_SHARED_SECRET)
        )
        self.last_uptime_ms: Dict[str, int] = {}
        self.verified_count: int = 0
        self.blocked_count: int = 0

    def reset_device_uptime(self, dev_id: Optional[str] = None) -> None:
        if dev_id is None:
            self.last_uptime_ms.clear()
        else:
            self.last_uptime_ms.pop(dev_id, None)

    def verify_line(self, json_line: str) -> VerificationResult:
        """
        Verify a raw JSON line from UART or simulator:
          1. Parse JSON envelope expecting string fields `raw` and `sig`.
          2. Verify HMAC-SHA256 over the exact `raw` string BEFORE parsing floats/numbers,
             using constant-time `hmac.compare_digest`.
          3. Parse and validate CSV fields.
          4. Enforce strict monotonic `uptime_ms > last_uptime_ms[dev_id]` anti-replay check.
        """
        try:
            envelope = json.loads(json_line)
        except json.JSONDecodeError as exc:
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="MALFORMED_JSON",
                reason=f"Invalid JSON frame: {exc.msg}",
                raw=json_line[:160],
            )

        if not isinstance(envelope, dict):
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="MALFORMED_ENVELOPE",
                reason="Telemetry envelope must be a JSON object",
                raw=json_line[:160],
            )

        raw = envelope.get("raw")
        sig = envelope.get("sig")
        if not isinstance(raw, str) or not isinstance(sig, str) or not raw or not sig:
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="MISSING_FIELDS",
                reason="Telemetry envelope requires non-empty string fields 'raw' and 'sig'",
                raw=str(raw)[:160] if raw is not None else None,
            )

        # Step 1: HMAC-SHA256 strictly on exact raw string BEFORE numeric/float parsing
        expected_sig = compute_hmac_hex(raw, self.shared_secret)
        provided_sig = sig.strip().lower()
        if not hmac.compare_digest(expected_sig, provided_sig):
            self.blocked_count += 1
            # Extract best-effort dev_id for logging only (never trusted)
            parts_preview = raw.split(",")
            dev_preview = parts_preview[1].strip() if len(parts_preview) > 1 else None
            return VerificationResult(
                ok=False,
                error_code="TAMPER_INVALID_SIG",
                reason="HMAC-SHA256 signature mismatch (tampered payload or forged key)",
                dev_id=dev_preview,
                raw=raw,
            )

        # Step 2: Parse CSV fields after cryptographic integrity is confirmed
        parts = raw.split(",")
        if len(parts) != 6:
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="MALFORMED_PAYLOAD",
                reason=f"Expected 6 CSV fields in raw payload, got {len(parts)}",
                raw=raw,
            )

        uptime_str, dev_id, room_id, class_id_str, status, conf_str = [p.strip() for p in parts]
        try:
            uptime_ms = int(uptime_str)
            class_id = int(class_id_str)
            confidence = float(conf_str)
        except ValueError as exc:
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="MALFORMED_VALUES",
                reason=f"Failed to parse numeric telemetry fields: {exc}",
                dev_id=dev_id or None,
                raw=raw,
            )

        if uptime_ms < 0 or not dev_id or not room_id:
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="INVALID_METADATA",
                reason="Negative uptime_ms or empty dev_id/room_id",
                dev_id=dev_id or None,
                uptime_ms=uptime_ms,
                raw=raw,
            )

        expected_status = CLASS_ID_TO_STATUS.get(class_id)
        if expected_status is None or status != expected_status:
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="INVALID_CLASS",
                reason=f"Invalid NPU class/status pair: {class_id}/{status}",
                dev_id=dev_id,
                uptime_ms=uptime_ms,
                raw=raw,
            )

        if not (0.0 <= confidence <= 1.0):
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="INVALID_CONFIDENCE",
                reason=f"Confidence out of [0, 1] range: {confidence}",
                dev_id=dev_id,
                uptime_ms=uptime_ms,
                raw=raw,
            )

        # Step 3: Anti-Replay check per dev_id
        prev_uptime = self.last_uptime_ms.get(dev_id)
        if prev_uptime is not None and uptime_ms <= prev_uptime:
            self.blocked_count += 1
            return VerificationResult(
                ok=False,
                error_code="REPLAY_BLOCKED",
                reason=(
                    f"Replay attack blocked for {dev_id}: "
                    f"uptime_ms={uptime_ms} <= last_uptime_ms={prev_uptime}"
                ),
                dev_id=dev_id,
                uptime_ms=uptime_ms,
                last_uptime_ms=prev_uptime,
                raw=raw,
            )

        # Accepted: advance monotonic counter and record verified packet
        self.last_uptime_ms[dev_id] = uptime_ms
        self.verified_count += 1
        packet = TelemetryPacket(
            uptime_ms=uptime_ms,
            dev_id=dev_id,
            room_id=room_id,
            class_id=class_id,
            status=status,
            confidence=confidence,
            raw=raw,
            sig=provided_sig,
        )
        return VerificationResult(
            ok=True,
            packet=packet,
            dev_id=dev_id,
            uptime_ms=uptime_ms,
            last_uptime_ms=prev_uptime,
            raw=raw,
        )
