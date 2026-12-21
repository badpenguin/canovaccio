"""Controller Editor: i controlli di una traccia (controller, pitch bend, aftertouch) come punti nel tempo.

2026-12-21, richiesta dell'utente: l'MCP scrive rampe, pitch bend e vibrato come serie di eventi, e nell'Event
Editor (una lista) non se ne vede la forma. Il Controller Editor mostra un controllo alla volta, scelto da una
tendina: il tempo in orizzontale, il valore in verticale. Scelte dell'utente:
- nella tendina sempre i tre controlli della tastiera (Pitch Bend, Modulation, Aftertouch) e i due del mixer
  (Volume, Pan); gli altri solo se ci sono già nei segmenti aperti;
- col mouse: click per aggiungere un punto, trascinare per spostarlo, cancellarlo (niente matita né linee, per ora);
- i punti si agganciano allo Snap; le note della traccia si vedono in chiaro sullo sfondo.

Qui la parte senza GTK: quali controlli mostrare, i punti di un controllo nei segmenti e i comandi (con Undo) che li
aggiungono, spostano e cancellano. Gli eventi stanno nei gruppi: i cloni cambiano insieme, come le note.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction

from .document import Command, Compound, SetAttribute
from .model import BEND, CC, PRESSURE, ControlEvent, Group, Segment, Song

# nomi dei controller noti (spostati qui dall'Event Editor il 2026-12-21, servono anche al Controller Editor)
CC_NAMES = {1: "Modulation", 2: "Breath", 4: "Foot", 5: "Portamento Time", 6: "Data Entry", 7: "Volume",
            8: "Balance", 10: "Pan", 11: "Expression", 12: "Effect 1", 13: "Effect 2", 16: "General 1",
            17: "General 2", 18: "General 3", 19: "General 4", 38: "Data Entry LSB", 64: "Sustain",
            65: "Portamento", 66: "Sostenuto", 67: "Soft", 68: "Legato", 69: "Hold 2", 71: "Resonance",
            72: "Release", 73: "Attack", 74: "Cutoff", 75: "Decay", 76: "Vibrato Rate", 77: "Vibrato Depth",
            78: "Vibrato Delay", 80: "General 5", 81: "General 6", 82: "General 7", 83: "General 8",
            84: "Portamento Control", 91: "Reverb", 92: "Tremolo", 93: "Chorus", 94: "Variation", 95: "Phaser",
            96: "Data +", 97: "Data −", 98: "NRPN LSB", 99: "NRPN MSB", 100: "RPN LSB", 101: "RPN MSB",
            120: "All Sound Off", 121: "Reset All Controllers", 123: "All Notes Off"}


@dataclass(frozen=True)
class Lane:
    """Un controllo mostrato dall'editor: tipo di evento (CC, BEND, PRESSURE) e, per i CC, il numero."""

    name: str
    kind: str
    number: int = 0

    @property
    def low(self) -> int:
        return -8192 if self.kind == BEND else 0

    @property
    def high(self) -> int:
        return 8191 if self.kind == BEND else 127

    @property
    def default(self) -> int:
        """Valore di riposo: il centro per pitch bend e pan, 0 per gli altri (linea di riferimento nel disegno)."""
        return 0 if self.kind == BEND else 64 if (self.kind == CC and self.number == 10) else 0

    def matches(self, event: ControlEvent) -> bool:
        return event.kind == self.kind and (self.kind != CC or event.number == self.number)

    def clamp(self, value: int) -> int:
        return max(self.low, min(self.high, int(value)))


# i tre controlli della tastiera e i due del mixer, sempre nella tendina (scelta dell'utente, 2026-12-21)
FIXED = [Lane("Volume", CC, 7), Lane("Pan", CC, 10), Lane("Modulation", CC, 1), Lane("Pitch Bend", BEND),
         Lane("Aftertouch", PRESSURE)]


@dataclass
class Point:
    """Un evento del controllo nel brano: posizione assoluta, l'evento e dove sta (segmento e gruppo)."""

    pos: Fraction
    event: ControlEvent
    segment: Segment
    group: Group


def _unique(segments: list[Segment]) -> list[Segment]:
    """Segmenti senza doppioni (stesso segmento scelto due volte)."""
    return list({id(s): s for s in segments}.values())


def lanes_for(song: Song, segments: list[Segment]) -> list[Lane]:
    """Controlli della tendina: quelli fissi, poi i CC che ci sono già nei segmenti (in ordine di numero, col nome
    noto o "CC n"). L'aftertouch polifonico, per tasto, non si mostra: qui un controllo ha una sola linea."""
    lanes = list(FIXED)
    numbers = sorted({e.number for s in _unique(segments) for e in song.groups[s.group_id].events if e.kind == CC}
                     - {lane.number for lane in FIXED if lane.kind == CC})
    lanes += [Lane(f"{CC_NAMES.get(n, 'CC')} ({n})" if n in CC_NAMES else f"CC {n}", CC, n) for n in numbers]
    return lanes


def lane_points(song: Song, segments: list[Segment], lane: Lane) -> list[Point]:
    """Punti del controllo nei segmenti, in ordine di tempo: solo quelli nella parte mostrata del segmento (un
    Resize dell'inizio o della fine nasconde il resto del gruppo)."""
    points = []
    for seg in _unique(segments):
        group = song.groups[seg.group_id]
        origin = song.segment_span(seg)[0]
        for e in group.events:
            rel = e.start - seg.trim  # dall'inizio di ciò che il segmento mostra
            if lane.matches(e) and 0 <= rel < seg.length:
                points.append(Point(origin + rel, e, seg, group))
    return sorted(points, key=lambda p: p.pos)


def segment_for(song: Song, segments: list[Segment], pos: Fraction) -> Segment | None:
    """Segmento modificabile (non un clone) fra quelli aperti che contiene la posizione."""
    for seg in _unique(segments):
        a, b = song.segment_span(seg)
        if a <= pos < b and seg.clone_of is None:
            return seg
    return None


def _set_events(changes: dict[int, tuple[Group, list]], label: str) -> Command | None:
    """Un passo di Undo che sostituisce gli eventi dei gruppi toccati (in ordine di tempo)."""
    commands = [SetAttribute(group, "events", sorted(events, key=lambda e: e.start), label)
                for group, events in changes.values() if events != group.events]
    if not commands:
        return None
    return commands[0] if len(commands) == 1 else Compound(commands, label)


def add_point(song: Song, seg: Segment, lane: Lane, pos: Fraction, value: int) -> Command | None:
    """Comando che aggiunge un punto del controllo in `pos` (dentro `seg`); un punto dello stesso controllo nello
    stesso istante viene sostituito."""
    group = song.groups[seg.group_id]
    rel = pos - song.segment_span(seg)[0] + seg.trim
    events = [e for e in group.events if not (lane.matches(e) and e.start == rel)]
    events.append(ControlEvent(rel, lane.kind, lane.number if lane.kind == CC else 0, lane.clamp(value)))
    return _set_events({id(group): (group, events)}, "Add controller point")


def move_point(song: Song, point: Point, lane: Lane, pos: Fraction, value: int) -> Command | None:
    """Comando che sposta un punto in `pos` (tenuto dentro il suo segmento) con il valore `value`; un altro punto
    dello stesso controllo già in quell'istante viene sostituito. None se non cambia niente."""
    seg, group = point.segment, point.group
    a, b = song.segment_span(seg)
    pos = max(a, min(pos, b - Fraction(1, 1920)))  # non fuori dal segmento (il punto sparirebbe)
    rel = pos - a + seg.trim
    moved = replace(point.event, start=rel, value=lane.clamp(value))
    if (moved.start, moved.value) == (point.event.start, point.event.value):
        return None
    events = [moved if e is point.event else e for e in group.events
              if e is point.event or not (lane.matches(e) and e.start == rel)]
    return _set_events({id(group): (group, events)}, "Move controller point")


def delete_points(points: list[Point]) -> Command | None:
    """Comando che cancella i punti (anche di gruppi diversi) in un passo solo."""
    gone = {id(p.event) for p in points}
    changes: dict[int, tuple[Group, list]] = {}
    for p in points:
        if id(p.group) not in changes:
            changes[id(p.group)] = (p.group, [e for e in p.group.events if id(e) not in gone])
    return _set_events(changes, "Delete controller points")


def value_text(lane: Lane, value: int) -> str:
    """Valore da mostrare: il pitch bend con il segno (e in semitoni con la ruota a ±2), gli altri come numero."""
    if lane.kind == BEND:
        return f"{value:+d} ({value / 8192 * 2:+.2f} st)"
    if lane.kind == CC and lane.number == 10:  # pan: sinistra / centro / destra
        return "C" if value == 64 else f"L{64 - value}" if value < 64 else f"R{value - 64}"
    return str(value)
