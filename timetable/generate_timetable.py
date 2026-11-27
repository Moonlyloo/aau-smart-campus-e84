"""Generate a fictitious one-week room booking timetable for AAU bookable academic spaces.

Reads room metadata from `output/aau_campusplan.db` (or falls back to `json/rooms.json`),
filters to unique bookable academic/teaching/meeting/lab/study rooms, and writes:
  1. `timetable/weekly_timetable.json` — standalone JSON keyed by day ("Monday"–"Sunday")
  2. `output/map/data/timetable_data.js` — offline `file://`-compatible JS bundle for the map
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
from pathlib import Path
from typing import Any

DAYS_OF_WEEK: list[str] = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]

LECTURE_HALL_NAMES: set[str] = {
    "Hörsaal 1",
    "HS 2",
    "Hörsaal 2",
    "Hörsaal 3",
    "Hörsaal 4",
    "Hörsaal 5",
    "Hörsaal 6",
    "Hörsaal 7",
    "Hörsaal 8",
    "Hörsaal 9",
    "Hörsaal 10",
    "Hörsaal 11",
    "Hörsaal A",
    "Hörsaal B",
    "Hörsaal C",
    "Omansaal",
    "Veranstaltungssaal",
    "Atrium",
    "Vorführraum",
}

SEMINAR_NAMES: set[str] = {
    "Seminarraum",
}

LAB_AND_SPECIAL_NAMES: set[str] = {
    "Labor",
    "Lehr-Labor",
    "Computerraum",
    "ICT-Labor",
    "Informatik-Werkstatt Experimentalraum/3D-Druck-Labor/Sonderarbeitsplätze",
    "Informatik-Werkstatt/Kreativraum",
    "Informatik-Werkstatt Beobachtungsraum/Sonderarbeitsplatz",
    "LivingLab",
    "Inspire Lab",
    "SustainAbilityLab",
    "Projektlabor",
    "Research Lab",
    "Labor Benutzerstudien",
    "Health Lab 1",
    "Health Lab 2",
    "Sportlabor",
    "Diagnostik 1",
    "Diagnostik 2",
    "Drohnenhalle",
    "Sprachtestzentrum",
    "Tonstudio",
    "Videostudio",
    "Videoschnittraum",
    "Schnitt 1",
    "Schnitt 2",
    "Schnitt 3",
    "Therapieraum 1",
    "Therapieraum 2",
    "Therapieraum 3",
    "Therapieraum 4",
    "Gruppentherapieraum",
    "Turnhalle",
    "Gymnastik, Tanzraum",
    "Krafttrainingsraum",
    "Werkstätte",
    "Werkstatt",
    "Elektrowerkstätte",
}

MEETING_NAMES: set[str] = {
    "Besprechungsraum",
    "Projektraum",
}

STUDY_AND_LOUNGE_NAMES: set[str] = {
    "Gruppenarbeitsraum",
    "Studierendenarbeitsraum",
    "Self Access Center",
    "Lesesaal",
    "Leseraum",
    "Bibliothek",
    "Mediathek",
    "Reflektorium",
    "Karl-Popper-Sammlung",
    "Katalograum",
    "Aufenthaltsraum",
    "Arbeits- und Aufenthaltsraum",
    "ÖH-Wohnzimmer",
    "ÖH Familienzimmer",
    "Aula",
    "Aula HSA",
    "Aula Omansaal",
    "Foyer HS C",
}

WALK_IN_UNBOOKED_NAMES: set[str] = {
    "Lesesaal",
    "Leseraum",
    "Bibliothek",
    "Mediathek",
    "Reflektorium",
    "Karl-Popper-Sammlung",
    "Katalograum",
    "Self Access Center",
    "Aufenthaltsraum",
    "Arbeits- und Aufenthaltsraum",
    "ÖH-Wohnzimmer",
    "ÖH Familienzimmer",
}

ALL_BOOKABLE_NAMES: set[str] = (
    LECTURE_HALL_NAMES
    | SEMINAR_NAMES
    | LAB_AND_SPECIAL_NAMES
    | MEETING_NAMES
    | STUDY_AND_LOUNGE_NAMES
)

# Probability that a room has ANY booking on [Mon, Tue, Wed, Thu, Fri, Sat, Sun]
BOOKING_PROBS: dict[str, list[float]] = {
    "lecture": [0.95, 0.96, 0.94, 0.95, 0.82, 0.32, 0.06],
    "seminar": [0.88, 0.90, 0.86, 0.88, 0.68, 0.24, 0.03],
    "lab": [0.76, 0.80, 0.78, 0.75, 0.56, 0.14, 0.02],
    "meeting": [0.68, 0.72, 0.70, 0.66, 0.50, 0.05, 0.00],
    "study": [0.45, 0.50, 0.45, 0.45, 0.30, 0.10, 0.00],
}

# Candidate non-overlapping daily slot blocks (start_hhmm, end_hhmm, is_evening)
WEEKDAY_SLOT_POOL: list[tuple[str, str, bool]] = [
    ("08:00", "09:30", False),
    ("08:15", "09:45", False),
    ("08:30", "10:00", False),
    ("10:00", "11:30", False),
    ("10:15", "11:45", False),
    ("10:00", "12:00", False),
    ("12:00", "13:30", False),
    ("12:15", "13:45", False),
    ("13:30", "15:00", False),
    ("14:00", "15:30", False),
    ("14:00", "16:00", False),
    ("14:15", "15:45", False),
    ("16:00", "17:30", False),
    ("16:00", "18:00", False),
    ("16:15", "17:45", False),
    ("18:00", "19:30", True),
    ("18:00", "20:00", True),
    ("19:30", "21:15", True),
    ("20:00", "21:30", True),
]

WEEKEND_SLOT_POOL: list[tuple[str, str, bool]] = [
    ("09:00", "12:00", False),
    ("09:30", "12:30", False),
    ("10:00", "13:00", False),
    ("13:00", "16:00", False),
    ("13:30", "17:00", False),
    ("14:00", "17:30", False),
    ("16:30", "19:30", True),
]

ACADEMIC_BOOKERS: list[str] = [
    "Prof. Gruber",
    "Prof. Hofer",
    "Prof. Pichler",
    "Prof. Steiner",
    "Prof. Moser",
    "Prof. Leitner",
    "Prof. Berger",
    "Prof. Fuchs",
    "Prof. Eder",
    "Prof. Fischer",
    "Prof. Schmid",
    "Prof. Winkler",
    "Prof. Weber",
    "Prof. Schwarz",
    "Prof. Maier",
    "Prof. Schneider",
    "Prof. Reiter",
    "Prof. Mayr",
    "Prof. Schmidt",
    "Prof. Wimmer",
    "Prof. Egger",
    "Prof. Brunner",
    "Prof. Lang",
    "Prof. Baumgartner",
    "Prof. Auer",
    "Prof. Binder",
    "Prof. Lechner",
    "Prof. Wolf",
    "Prof. Wallner",
    "Prof. Aigner",
    "Prof. Ebner",
    "Prof. Koller",
    "Prof. Lehner",
    "Prof. Haas",
    "Prof. Schuster",
    "Prof. Heiß",
    "Prof. Krenn",
    "Prof. Ortner",
    "Prof. Strasser",
    "Prof. Lackner",
    "Assoc. Prof. Novak",
    "Assoc. Prof. Horvat",
    "Assoc. Prof. Kovač",
    "Assoc. Prof. Rossi",
    "Assoc. Prof. Smith",
    "Assoc. Prof. Chen",
    "Assoc. Prof. Lindner",
    "Assoc. Prof. Riedl",
    "Assoc. Prof. Petrov",
    "Assoc. Prof. Albrecht",
    "Dr. Kaufmann",
    "Dr. Krammer",
    "Dr. Seidl",
    "Dr. Weiss",
    "Dr. Holzer",
    "Dr. Prinz",
    "Dr. Stadler",
    "Dr. Böhm",
    "Dr. Hauser",
    "Dr. Bernardi",
    "Dr. Resch",
    "Dr. Takahashi",
    "Dr. Kofler",
    "Dr. Zechner",
    "Dr. Kogler",
    "Dr. Pirker",
    "Dr. Rainer",
    "Dr. Hafner",
    "Dr. Knapp",
    "Dr. Unterberger",
    "Mag. Graf",
    "Mag. Sommer",
    "Mag. Winter",
    "Mag. Pacher",
    "Mag. Petschnig",
    "Mag. Mikl",
    "DI Dr. Schranz",
    "DI Dr. Hütter",
    "DI Dr. Rauter",
    "DI Dr. Sabitzer",
]

STUDY_AND_MEETING_BOOKERS: list[str] = [
    "ÖH Studienvertretung",
    "Projektgruppe Informatik",
    "Institutsbesprechung",
    "Forschungsgruppe Smart Grids",
    "Tutorium Mathematik",
    "Lernkreis BWL",
    "Doktorandenseminar",
    "Studienberatung",
    "Arbeitsgruppe Nachhaltigkeit",
    "Qualitätsmanagement-Team",
]


def _hhmm_to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def classify_room(name: str) -> str | None:
    """Return booking profile category for a German map room name, or None if not bookable."""
    if name in LECTURE_HALL_NAMES:
        return "lecture"
    if name in SEMINAR_NAMES:
        return "seminar"
    if name in LAB_AND_SPECIAL_NAMES:
        return "lab"
    if name in MEETING_NAMES:
        return "meeting"
    if name in STUDY_AND_LOUNGE_NAMES:
        return "study"
    return None


def _row_priority(
    code: str,
    name: str,
    type_name: str | None,
    capacity: int | None,
    has_api: bool,
) -> tuple[int, int, int, int, int]:
    is_bookable = 1 if name in ALL_BOOKABLE_NAMES else 0
    has_desc = 1 if (name and name != code) else 0
    prefers_full_hs = 1 if name.startswith("Hörsaal") else 0
    is_aud = 1 if type_name == "Auditorium" else 0
    has_cap = 1 if (capacity or 0) > 0 else 0
    return (is_bookable, prefers_full_hs, has_desc, is_aud + has_cap, 1 if has_api else 0)


def load_bookable_rooms_from_db(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        best_by_code: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
            """
            SELECT room_code, room_name, building_name, floor_num, type_name, capacity, has_api_metadata
            FROM v_rooms_full
            WHERE room_code IS NOT NULL AND TRIM(room_code) != ''
            """
        ):
            code = r["room_code"].strip()
            name = (r["room_name"] or "").strip()
            candidate = {
                "room_id": code,
                "name": name,
                "building": r["building_name"] or "",
                "floor": r["floor_num"] if r["floor_num"] is not None else 999,
                "type_name": r["type_name"],
                "capacity": r["capacity"],
                "has_api": bool(r["has_api_metadata"]),
            }
            prev = best_by_code.get(code)
            if prev is None or _row_priority(
                code, name, candidate["type_name"], candidate["capacity"], candidate["has_api"]
            ) > _row_priority(
                code, prev["name"], prev["type_name"], prev["capacity"], prev["has_api"]
            ):
                best_by_code[code] = candidate
    finally:
        conn.close()

    rooms = [
        item
        for item in best_by_code.values()
        if classify_room(item["name"]) is not None
    ]
    rooms.sort(key=lambda x: (x["building"], x["floor"], x["room_id"]))
    return rooms


def load_bookable_rooms_from_json(json_path: Path) -> list[dict[str, Any]]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    best_by_code: dict[str, dict[str, Any]] = {}
    for r in data.get("rooms", []):
        code = (r.get("code") or "").strip()
        if not code:
            continue
        name = (r.get("name") or "").strip()
        candidate = {
            "room_id": code,
            "name": name,
            "building": r.get("building") or "",
            "floor": r.get("floor") if r.get("floor") is not None else 999,
            "type_name": r.get("type"),
            "capacity": r.get("capacity"),
            "has_api": not bool(r.get("wfs_only")),
        }
        prev = best_by_code.get(code)
        if prev is None or _row_priority(
            code, name, candidate["type_name"], candidate["capacity"], candidate["has_api"]
        ) > _row_priority(
            code, prev["name"], prev["type_name"], prev["capacity"], prev["has_api"]
        ):
            best_by_code[code] = candidate

    rooms = [
        item
        for item in best_by_code.values()
        if classify_room(item["name"]) is not None
    ]
    rooms.sort(key=lambda x: (x["building"], x["floor"], x["room_id"]))
    return rooms


def _pick_daily_slots(
    rng: random.Random,
    category: str,
    is_weekend: bool,
    room_name: str,
) -> list[tuple[str, str]]:
    """Pick 1 to 5 non-overlapping (start, end) slots for a booked room on a given day."""
    if is_weekend:
        target_count = rng.choices([1, 2], weights=[0.72, 0.28])[0]
        pool = WEEKEND_SLOT_POOL
    else:
        if category == "lecture":
            target_count = rng.choices([2, 3, 4, 5], weights=[0.15, 0.35, 0.35, 0.15])[0]
        elif category == "seminar":
            target_count = rng.choices([2, 3, 4], weights=[0.30, 0.45, 0.25])[0]
        elif category == "lab":
            target_count = rng.choices([1, 2, 3], weights=[0.30, 0.45, 0.25])[0]
        elif category == "meeting":
            target_count = rng.choices([1, 2, 3], weights=[0.40, 0.40, 0.20])[0]
        else:
            target_count = rng.choices([1, 2], weights=[0.70, 0.30])[0]
        pool = WEEKDAY_SLOT_POOL

    is_sports = room_name in {"Turnhalle", "Gymnastik, Tanzraum", "Krafttrainingsraum"}
    weighted_candidates: list[tuple[str, str]] = []
    shuffled = list(pool)
    rng.shuffle(shuffled)

    # Bias daytime vs evening slots realistically (sports & lecture halls have more evening courses)
    ordered = sorted(
        shuffled,
        key=lambda s: (
            0
            if (not s[2] or is_sports or rng.random() < (0.35 if category in {"lecture", "seminar"} else 0.18))
            else 1
        ),
    )

    chosen: list[tuple[int, int, str, str]] = []
    for start_s, end_s, _is_eve in ordered:
        s_min = _hhmm_to_min(start_s)
        e_min = _hhmm_to_min(end_s)
        # Require at least 15 minutes buffer or exact boundary non-overlap
        if all(e_min <= cs or s_min >= ce for cs, ce, _, _ in chosen):
            chosen.append((s_min, e_min, start_s, end_s))
            if len(chosen) >= target_count:
                break

    chosen.sort(key=lambda t: t[0])
    return [(s_str, e_str) for _, _, s_str, e_str in chosen]


def build_weekly_timetable(
    rooms: list[dict[str, Any]], seed: int = 2026
) -> dict[str, list[dict[str, Any]]]:
    rng = random.Random(seed)
    timetable: dict[str, list[dict[str, Any]]] = {}

    for day_idx, day_name in enumerate(DAYS_OF_WEEK):
        day_entries: list[dict[str, Any]] = []
        is_weekend = day_idx >= 5

        for room in rooms:
            category = classify_room(room["name"]) or "seminar"
            prob = BOOKING_PROBS[category][day_idx]

            if room["name"] in WALK_IN_UNBOOKED_NAMES:
                prob = 0.0

            is_booked = rng.random() < prob

            if day_name == "Monday" and room["room_id"] == "Z.1.09":
                is_booked = True

            if is_booked:
                slots = _pick_daily_slots(rng, category, is_weekend, room["name"])
                parts: list[str] = []
                used_people: set[str] = set()
                for start_s, end_s in slots:
                    if category in {"study", "meeting"} and rng.random() < 0.35:
                        candidates = [p for p in STUDY_AND_MEETING_BOOKERS if p not in used_people] or STUDY_AND_MEETING_BOOKERS
                    else:
                        candidates = [p for p in ACADEMIC_BOOKERS if p not in used_people] or ACADEMIC_BOOKERS
                    person = rng.choice(candidates)
                    used_people.add(person)
                    parts.append(f"{person} ({start_s}-{end_s})")
                booked_by: str | None = ", ".join(parts)
            else:
                booked_by = None

            day_entries.append(
                {
                    "room_id": room["room_id"],
                    "name": room["name"],
                    "booked_in_calendar": is_booked,
                    "booked_by": booked_by,
                }
            )

        timetable[day_name] = day_entries

    return timetable


def write_map_timetable_js(timetable: dict[str, list[dict[str, Any]]], map_js_path: Path) -> None:
    """Write `window.AAU_TIMETABLE_DATA = ...;` so the offline map works directly via file://."""
    map_js_path.parent.mkdir(parents=True, exist_ok=True)
    compact_json = json.dumps(timetable, ensure_ascii=False, separators=(",", ":"))
    map_js_path.write_text(
        f"window.AAU_TIMETABLE_DATA = {compact_json};\n",
        encoding="utf-8",
    )


def main() -> int:
    root_dir = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Generate fictitious weekly room booking timetable for AAU campus map."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=root_dir / "output" / "aau_campusplan.db",
        help="Path to SQLite database (default: ../output/aau_campusplan.db)",
    )
    parser.add_argument(
        "--rooms-json",
        type=Path,
        default=root_dir / "json" / "rooms.json",
        help="Fallback rooms.json path if SQLite DB is absent (default: ../json/rooms.json)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent / "weekly_timetable.json",
        help="Output JSON file path (default: ./weekly_timetable.json)",
    )
    parser.add_argument(
        "--map-js",
        type=Path,
        default=root_dir / "output" / "map" / "data" / "timetable_data.js",
        help="Output JS bundle for offline map (default: ../output/map/data/timetable_data.js)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2026,
        help="Random seed for reproducible bookings (default: 2026)",
    )
    args = parser.parse_args()

    if args.db.exists():
        rooms = load_bookable_rooms_from_db(args.db)
    elif args.rooms_json.exists():
        rooms = load_bookable_rooms_from_json(args.rooms_json)
    else:
        raise SystemExit(f"Neither {args.db} nor {args.rooms_json} found.")

    timetable = build_weekly_timetable(rooms, seed=args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(timetable, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    write_map_timetable_js(timetable, args.map_js)

    print(f"Wrote {args.out} ({args.out.stat().st_size / 1024:.1f} KB)")
    print(f"Wrote {args.map_js} ({args.map_js.stat().st_size / 1024:.1f} KB)")
    print(f"Bookable academic spaces per day: {len(rooms)}")
    for day in DAYS_OF_WEEK:
        booked_count = sum(1 for r in timetable[day] if r["booked_in_calendar"])
        print(f"  {day:<9}: {booked_count:>3} booked / {len(rooms) - booked_count:>3} free")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
