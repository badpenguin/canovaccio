"""Strumenti MCP sul brano aperto (2026-12-21, richiesta dell'utente: generare musica e modificare il brano da un
client MCP come Claude Code). Senza GTK: ogni strumento lavora su un `Context` (documento aperto, transport,
messaggi nella riga di stato) ed è coperto dai test.

Convenzioni dei dati scambiati col client (pensate per un modello linguistico, esatte come il modello del brano):
- misure da 1 (come nel righello), `at` = spostamento dall'inizio della misura in semibrevi ("0", "1/4", "3/8",
  "1/12" per le terzine), durate in semibrevi ("1/4" = semiminima);
- altezze come nome di nota con ottava scientifica ("C4" = Do centrale = MIDI 60, "F#3", "Bb2") o numero MIDI
  (batteria: numeri della mappa GM, es. 36 cassa, 38 rullante, 42 charleston chiuso);
- strumenti col numero General MIDI 1–128, come nel menu dello strumento di Canovaccio;
- tracce per id, per nome o per numero (da 1, nell'ordine della scheda Tracks).

Ogni strumento che cambia il brano esegue un solo comando (un passo di Ctrl+Z, nome "MCP: …").
Nei cloni (copie collegate) le note sono condivise: scriverne una parte cambia tutte le copie, come nell'editor.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from ..core.chord_track import CANCEL, CHORDS, ChordEvent, kind_name, segment_chords
from ..core.clef import BASS, TREBLE
from ..core.document import (AddNotes, AddSegments, AddTrack, Command, Compound, DeleteNotes, DeleteSegments,
                             DeleteTrack, Document, EditNotes, MoveSegments, MoveTrack, ResizeSegment, SetAttribute,
                             SetSlurs, SetSongTables)
from ..core.instrument import GMInstrument
from ..core.key import Key
from ..core.model import BEND, CC, POLY_PRESSURE, ControlEvent, Group, Note, Segment, Song, Track
from ..core.pitch import STEP_SEMITONES, Pitch, Spelling
from ..core.timeline import TimeSignature
from ..output.transport import State

DRUM_CHANNEL = 10  # canale GM della batteria
MAX_NOTES = 4000  # note per chiamata: limite di sicurezza contro richieste enormi


class ToolError(Exception):
    """Errore da riportare al client come risultato dello strumento (isError), non come guasto del server."""


@dataclass
class Context:
    """Quello che serve agli strumenti, fornito dalla finestra: il documento aperto (letto a ogni chiamata, il
    brano può cambiare), il transport del play e un messaggio nella riga di stato."""

    document: Callable[[], Document | None]
    transport: Any = None
    message: Callable[[str], None] = lambda _text: None
    # Mute / Solo come i pulsanti M e S della scheda Tracks (che così si aggiornano); None nei test
    set_listen: Callable[[Track, bool | None, bool | None], None] | None = None
    # 2026-12-21: play in loop (secondi) e apertura di griglia/partitura, dalla finestra; None nei test
    loop: Callable[[tuple[float, float]], None] | None = None
    show: Callable[[Track, list, str], None] | None = None


# --- conversioni ---------------------------------------------------------------------------------------------


def _fraction(value, what: str) -> Fraction:
    """Numero esatto da "1/4", "0.25", 3 o 0.5: posizioni e durate in semibrevi."""
    try:
        result = Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError):
        raise ToolError(f"{what}: not a number ({value!r}); use fractions of a whole note like \"1/4\"") from None
    if result < 0:
        raise ToolError(f"{what}: must not be negative ({value})")
    return result


def _text(value: Fraction) -> str:
    """Frazione come testo ("1/4", "0", "3")."""
    return str(value)


def parse_pitch(value) -> tuple[int, Spelling | None]:
    """Altezza da numero MIDI o da nome con ottava ("C4", "F#3", "Bb-1"): (MIDI, grafia scelta o None)."""
    if isinstance(value, bool):
        raise ToolError(f"pitch: invalid value {value!r}")
    if isinstance(value, int) or (isinstance(value, str) and value.strip().lstrip("-").isdigit()):
        midi = int(value)
        spelling = None
    else:
        text = str(value).strip()
        # nome di nota: lettera, alterazioni (#, ##, b, bb), poi l'ottava (anche negativa)
        i = 1
        while i < len(text) and text[i] in "#b":
            i += 1
        try:
            spelling = Spelling.parse(text[:i])
            octave = int(text[i:])
        except (ValueError, KeyError, IndexError):
            raise ToolError(f"pitch: {value!r} is not a note name like C4, F#3, Bb2 or a MIDI number") from None
        midi = Pitch(spelling, octave).midi
    if not 0 <= midi <= 127:
        raise ToolError(f"pitch: {value!r} is outside the MIDI range 0–127")
    return midi, spelling


def _bar_index(song: Song, bar, what: str = "bar") -> int:
    """Misura da 1 (come nel righello) → indice da 0, controllato."""
    try:
        number = int(bar)
    except (TypeError, ValueError):
        raise ToolError(f"{what}: not a bar number ({bar!r})") from None
    if number < 1 or number > 10000:
        raise ToolError(f"{what}: bar numbers start at 1 ({bar})")
    return number - 1


def _range(song: Song, from_bar, to_bar) -> tuple[int, int, Fraction, Fraction]:
    """Intervallo di misure da 1, `to_bar` compresa: (indice prima, indice dopo l'ultima, inizio, fine)."""
    first = _bar_index(song, from_bar, "from_bar")
    last = _bar_index(song, to_bar, "to_bar") if to_bar is not None else first
    if last < first:
        raise ToolError(f"to_bar ({to_bar}) comes before from_bar ({from_bar})")
    return first, last + 1, song.meters.bar_start(first), song.meters.bar_start(last + 1)


def _where(song: Song, pos: Fraction) -> dict:
    """Posizione assoluta → {"bar": da 1, "at": spostamento nella misura}."""
    bar = song.meters.bar_at(pos)
    return {"bar": bar + 1, "at": _text(pos - song.meters.bar_start(bar))}


def _absolute(song: Song, bar, at, what: str) -> Fraction:
    """{"bar", "at"} del client → posizione assoluta, con `at` dentro la misura."""
    index = _bar_index(song, bar, f"{what}.bar")
    offset = _fraction(at if at is not None else 0, f"{what}.at")
    length = song.meters.at(index).bar_length
    if offset >= length:
        raise ToolError(f"{what}.at ({offset}) is past the end of bar {index + 1} (length {length}); "
                        "use the next bar instead")
    return song.meters.bar_start(index) + offset


def _instrument_text(track: Track) -> str:
    return track.instrument.display_name


def _program(value) -> int:
    """Numero GM 1–128 del client → programma 0–127 del modello."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"program: not a number ({value!r})") from None
    if not 1 <= number <= 128:
        raise ToolError(f"program: General MIDI programs go from 1 to 128 ({value})")
    return number - 1


def find_track(song: Song, ref, notes_only: bool = False) -> Track:
    """Traccia per id, nome (anche senza maiuscole) o numero da 1 nell'ordine della scheda Tracks."""
    if ref is None or ref == "":
        raise ToolError("track: missing")
    text = str(ref).strip()
    found = next((t for t in song.tracks if t.id == text), None)
    if found is None and text.isdigit() and 1 <= int(text) <= len(song.tracks):
        found = song.tracks[int(text) - 1]
    if found is None:
        found = next((t for t in song.tracks if t.name.lower() == text.lower()), None)
    if found is None:
        names = ", ".join(f"{i + 1}: {t.name}" for i, t in enumerate(song.tracks))
        raise ToolError(f"track {ref!r} not found; tracks are {names or 'none'}")
    if notes_only and found.kind == CHORDS:
        raise ToolError("this is the chord track: use set_chords for chords")
    return found


# --- accordi -------------------------------------------------------------------------------------------------

# sigle d'accordo → tipo Yamaha: i nomi di Canovaccio (kind_name) più le grafie comuni
_KINDS = {kind_name(k): k for k in range(CANCEL) if not kind_name(k).startswith("(")}
_KINDS.update({
    "maj": 0, "M": 0, "major": 0, "min": 8, "minor": 8, "-": 8, "maj7": 2, "M7": 2, "Δ": 2, "Δ7": 2,
    "maj9": 5, "M9": 5, "Maj9": 5, "6/9": 6, "69": 6, "+": 7, "m9": 13, "min7": 10, "-7": 10, "m7(b5)": 11,
    "ø": 11, "ø7": 11, "°": 17, "o": 17, "°7": 18, "o7": 18, "9": 22, "7(9)": 22, "13": 24, "7b9": 25, "7#9": 27,
    "7b13": 26, "7#11": 23, "7sus": 20, "7sus4": 20, "sus": 32, "sus4": 32, "sus2": 33, "add9": 4, "add2": 4,
    "5": 31, "aug": 7, "aug7": 29, "7#5": 29, "7+": 29, "maj7#5": 28, "m(maj7)": 15, "mM7": 15, "mmaj7": 15,
    "m7b5": 11, "dim": 17, "dim7": 18, "m6": 9, "6": 1, "7": 19, "m7": 10, "m11": 14, "m7(11)": 14,
})


def parse_chord(text: str) -> tuple[str, int, str]:
    """Sigla d'accordo ("Am7", "F#m7b5", "C/E", "Bbmaj7", "N.C.") → (fondamentale, tipo Yamaha, basso)."""
    name = str(text).strip()
    if name.upper().replace(".", "") in ("NC", "N/C"):
        return "C", CANCEL, ""
    if not name or name[0].upper() not in STEP_SEMITONES:
        raise ToolError(f"chord {text!r}: it must start with a note name (C, F#, Bb…)")
    root_len = 2 if len(name) > 1 and name[1] in "#b" else 1
    root, rest = name[0].upper() + name[1:root_len], name[root_len:]
    bass = ""
    # basso dell'accordo con barra: dopo l'ultima "/" c'è un nome di nota ("6/9" non è un basso)
    if "/" in rest:
        head, tail = rest.rsplit("/", 1)
        if tail and tail[0].upper() in STEP_SEMITONES and len(tail) <= 2 and (len(tail) == 1 or tail[1] in "#b"):
            rest, bass = head, tail[0].upper() + tail[1:]
    kind = _KINDS.get(rest, _KINDS.get(rest.replace("(", "").replace(")", "")))
    if kind is None:
        known = ", ".join(sorted(k for k in _KINDS if k)[:40])
        raise ToolError(f"chord {text!r}: unknown chord type {rest!r}; known types include {known}")
    return root, kind, bass


# --- lettura -------------------------------------------------------------------------------------------------


def _doc(ctx: Context) -> Document:
    doc = ctx.document()
    if doc is None:
        raise ToolError("No song is open in Canovaccio: open or create one first (File › New / Open…).")
    return doc


def get_song(ctx: Context, args: dict) -> dict:
    """Panoramica del brano: tabelle, tracce con i segmenti, traccia accordi e stili, posizione del play."""
    song = _doc(ctx).song
    tracks = []
    for i, t in enumerate(song.tracks):
        segments = []
        for seg in t.segments:
            start, end = song.segment_span(seg)
            segments.append({"id": seg.id, "label": song.display_label(seg), "start": _where(song, start),
                             "end": _where(song, end), "clone": seg.clone_of is not None,
                             "transpose": seg.transpose})
        item = {"number": i + 1, "id": t.id, "name": t.name, "kind": t.kind, "channel": t.channel,
                "instrument": _instrument_text(t), "mute": t.mute, "solo": t.solo, "segments": segments}
        if t.kind == CHORDS:
            item["styles"] = list(t.styles)
            item["chords"] = _chords_out(song, t)
            for seg, out in zip(t.segments, segments):
                out.update({"style": seg.style, "section": seg.section, "fill": seg.fill})
        else:
            item["note_count"] = sum(1 for _ in song.placed_notes(t))
        tracks.append(item)
    return {
        "title": song.title,
        "bars": song.bar_count,
        "tempo": [{"bar": song.meters.bar_at(e.at) + 1, "bpm": e.value} for e in song.tempos],
        "time_signature": [{"bar": e.at + 1, "value": str(e.value)} for e in song.meters],
        "key": [{"bar": e.at + 1, "value": str(e.value)} for e in song.keys],
        "tracks": tracks,
        "playback": _playback(ctx, song),
    }


def _chords_out(song: Song, track: Track) -> list[dict]:
    """Accordi della traccia accordi in posizione assoluta, in ordine."""
    out = []
    for seg in track.segments:
        origin, _end = song.segment_span(seg)
        for rel, e in segment_chords(song, seg):
            out.append({**_where(song, origin + rel), "chord": e.name})
    out.sort(key=lambda c: (c["bar"], Fraction(c["at"])))
    return out


def _playback(ctx: Context, song: Song) -> dict:
    """Stato del play e misura dove sta."""
    transport = ctx.transport
    if transport is None:
        return {"state": "unavailable"}
    # 2026-12-21: durante il play la posizione cambia di continuo e veniva fuori come "13/149252": si arrotonda a 1/64
    pos = Fraction(round(song.tempos.position(transport.position) * 64), 64)
    return {"state": transport.state.name.lower(), **_where(song, pos)}


def read_notes(ctx: Context, args: dict) -> dict:
    """Le note di una traccia nelle misure indicate, nel formato di write_notes."""
    song = _doc(ctx).song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar", 1), args.get("to_bar", song.bar_count))
    notes = []
    for p in song.placed_notes(track):
        if start <= p.start < end:
            item = {**_where(song, p.start), "dur": _text(p.duration), "pitch": str(song.spell(p)), "midi": p.midi,
                    "vel": p.note.velocity}
            if p.note.staccato:
                item["staccato"] = True
            if p.note.tie_next:
                item["tie"] = True
            if p.note.voice != 1:
                item["voice"] = p.note.voice
            if p.note.strum:
                item["strum"] = p.note.strum
            notes.append(item)
    return {"track": track.name, "from_bar": args.get("from_bar", 1), "to_bar": args.get("to_bar", song.bar_count),
            "notes": notes, "slurs": _slurs_out(song, track, start, end)}


def _slurs_out(song: Song, track: Track, start: Fraction, end: Fraction) -> list[dict]:
    """Legature di frase (slur) che iniziano in [start, end), come in write_notes: prima e ultima nota per posizione
    (con altezza e voce). In un clone lo slur è del gruppo e compare in ogni copia. 2026-12-21."""
    placed = {(p.segment.id, p.note.id): p for p in song.placed_notes(track)}

    def end_point(p) -> dict:
        point = {**_where(song, p.start), "pitch": str(song.spell(p))}
        if p.note.voice != 1:
            point["voice"] = p.note.voice
        return point

    out = []
    for seg in track.segments:
        for a, b in song.groups[seg.group_id].slurs:
            pa, pb = placed.get((seg.id, a)), placed.get((seg.id, b))
            if pa is not None and pb is not None and start <= pa.start < end:
                out.append({"from": end_point(pa), "to": end_point(pb)})
    return sorted(out, key=lambda x: (x["from"]["bar"], _fraction(x["from"]["at"], "at")))


# --- scrittura delle note ------------------------------------------------------------------------------------


@dataclass
class _NewNote:
    start: Fraction  # posizione assoluta nel brano
    duration: Fraction
    midi: int
    velocity: int
    spelling: Spelling | None
    staccato: bool = False
    tie: bool = False
    voice: int = 1
    strum: str | None = None  # pennata dell'accordo: "down" / "up" (2026-12-21)


def _parse_notes(song: Song, track: Track, notes: list, start: Fraction, end: Fraction) -> list[_NewNote]:
    """Note del client, controllate: dentro l'intervallo, durata positiva, velocity 1–127."""
    if not isinstance(notes, list):
        raise ToolError("notes: must be a list")
    if len(notes) > MAX_NOTES:
        raise ToolError(f"notes: at most {MAX_NOTES} notes per call")
    out = []
    for i, n in enumerate(notes):
        what = f"notes[{i}]"
        if not isinstance(n, dict):
            raise ToolError(f"{what}: must be an object with bar, at, dur, pitch")
        pos = _absolute(song, n.get("bar"), n.get("at", 0), what)
        if not start <= pos < end:
            raise ToolError(f"{what}: bar {n.get('bar')} is outside from_bar–to_bar")
        duration = _fraction(n.get("dur", "1/4"), f"{what}.dur")
        if duration <= 0:
            raise ToolError(f"{what}.dur: must be longer than 0")
        midi, spelling = parse_pitch(n.get("pitch"))
        velocity = int(n.get("vel", track.velocity))
        if not 1 <= velocity <= 127:
            raise ToolError(f"{what}.vel: velocity goes from 1 to 127")
        voice = int(n.get("voice", 1))
        strum = n.get("strum")
        if strum not in (None, "", "down", "up"):
            raise ToolError(f"{what}.strum: \"down\" or \"up\"")
        out.append(_NewNote(pos, duration, midi, velocity, spelling, bool(n.get("staccato", False)),
                            bool(n.get("tie", False)), voice if voice in (1, 2) else 1, strum or None))
    return out


def _notes_in(song: Song, track: Track, start: Fraction, end: Fraction) -> list:
    """Note piazzate (core.model.PlacedNote) che iniziano in [start, end), ognuna una volta sola: un clone mostra
    le stesse note del gruppo dell'originale, e cambiarle una volta le cambia in tutte le copie."""
    seen, out = set(), []
    for p in song.placed_notes(track):
        if start <= p.start < end and id(p.note) not in seen:
            seen.add(id(p.note))
            out.append(p)
    return out


def _free_spans(song: Song, track: Track, start: Fraction, end: Fraction) -> list[tuple[Fraction, Fraction]]:
    """Tratti di [start, end) dove la traccia non ha segmenti."""
    spans = [(start, end)]
    for seg in track.segments:
        a, b = song.segment_span(seg)
        # si toglie il segmento da ogni tratto libero che tocca
        spans = [part for x0, x1 in spans for part in ((x0, min(x1, a)), (max(x0, b), x1)) if part[1] > part[0]]
    return spans


@dataclass
class _Cover:
    """Dove scrivere in una traccia: i segmenti che ci sono più quelli nuovi creati nei tratti liberi."""

    added: list  # [(traccia, segmento nuovo, gruppo nuovo)] per AddSegments
    targets: list  # [(segmento, inizio, fine)] in posizione assoluta
    groups: dict  # id del segmento nuovo → il suo gruppo (non ancora nel brano)

    def at(self, song: Song, pos: Fraction) -> tuple[Segment, Group, Fraction, Fraction]:
        """(segmento, gruppo, inizio, fine) che contiene `pos`."""
        found = next(((seg, a, b) for seg, a, b in self.targets if a <= pos < b), None)
        if found is None:  # non succede: i tratti liberi sono coperti da `cover`
            raise ToolError("internal error: no segment for a position")
        seg, a, b = found
        return seg, self.groups.get(seg.id) or song.groups[seg.group_id], a, b


def cover(song: Song, track: Track, spans: list[tuple[Fraction, Fraction]], start: Fraction,
          end: Fraction) -> _Cover:
    """Segmenti per scrivere in [start, end) cose che occupano `spans` (inizio, fine): dove la traccia non ha
    segmenti se ne crea uno per tratto libero, dalla misura della prima cosa alla fine dell'ultima.
    2026-12-21: estratto da write_notes, serve anche a controller, fade e sigle d'accordo."""
    targets = [(seg, *song.segment_span(seg)) for seg in track.segments]
    added: list[tuple[Track, Segment, Group]] = []
    for a, b in _free_spans(song, track, start, end):
        inside = [(s, e) for s, e in spans if a <= s < b]
        if not inside:
            continue
        # segmento nuovo: dalla misura della prima cosa (non prima del tratto libero) alla fine dell'ultima;
        # la fine è sempre dopo l'inizio, perché ogni cosa inizia dentro il tratto libero e dura almeno un attimo
        first_bar = song.meters.bar_at(min(s for s, _e in inside))
        seg_start = max(a, song.meters.bar_start(first_bar))
        seg_end = min(b, max(song.meters.bar_start(song.meters.bar_ceil(max(e, s + Fraction(1, 64))))
                             for s, e in inside))
        bar, offset = song.split_position(seg_start)
        group = Group(track.name, max(song.meters.bar_ceil(seg_end) - bar, 1))
        seg = Segment(group.id, bar, seg_end - seg_start, offset=offset)
        added.append((track, seg, group))
        targets.append((seg, seg_start, seg_end))
    return _Cover(added, targets, {seg.id: group for _t, seg, group in added})


def note_commands(song: Song, track: Track, new: list[_NewNote], start: Fraction, end: Fraction,
                  replace: bool, slurs: list | None = None) -> tuple[list[Command], list[str]]:
    """Comandi che scrivono le note in [start, end): con `replace` tolgono prima quelle che iniziano lì (e i loro slur);
    dove la traccia non ha segmenti ne creano (`cover`). `slurs` = [(indice in `new` della prima nota, indice
    dell'ultima)]: legature di frase fra le note scritte (2026-12-21). Ritorna (comandi, avvisi)."""
    commands: list[Command] = []
    warnings: list[str] = []
    removed: set[str] = set()  # id delle note tolte: i loro slur se ne vanno con loro
    if replace:
        items = [(song.groups[p.segment.group_id], p.note) for p in _notes_in(song, track, start, end)]
        if items:
            commands.append(DeleteNotes(items))
            removed = {n.id for _g, n in items}
    place = cover(song, track, [(n.start, n.start + n.duration) for n in new], start, end)
    if place.added:
        commands.append(AddSegments(place.added))
    items = []
    cut = 0
    for n in new:
        seg, group, a, b = place.at(song, n.start)
        if n.start + n.duration > b:
            cut += 1
        midi = n.midi - seg.transpose  # nel gruppo l'altezza è prima della trasposizione del segmento
        if not 0 <= midi <= 127:
            raise ToolError(f"pitch {n.midi} is out of range once the segment transposition is removed")
        spelling = n.spelling if n.spelling is not None and seg.transpose == 0 else None
        items.append((group, Note(n.start - a + seg.trim, n.duration, midi, n.velocity, n.voice, spelling,
                                  tie_next=n.tie, staccato=n.staccato, strum=n.strum)))
    if items:
        commands.append(AddNotes(items))
    # slur: quelli delle note tolte spariscono, i nuovi vanno nel gruppo delle loro note (un passo solo con le note)
    slur_groups: dict[str, tuple[Group, list]] = {}
    for seg in track.segments:
        group = song.groups[seg.group_id]
        if any(a in removed or b in removed for a, b in group.slurs):
            slur_groups[group.id] = (group, [(a, b) for a, b in group.slurs if a not in removed and b not in removed])
    for i, j in slurs or []:
        (ga, na), (gb, nb) = items[i], items[j]
        if ga is not gb:
            raise ToolError("a slur must start and end in the same segment")
        group, current = slur_groups.get(ga.id, (ga, list(ga.slurs)))
        slur_groups[ga.id] = (group, current + [(na.id, nb.id)])
    commands += [SetSlurs(group, current) for group, current in slur_groups.values()]
    if cut:
        warnings.append(f"{cut} notes go past the end of their segment: the part after it is hidden")
    return commands, warnings


def write_notes(ctx: Context, args: dict) -> dict:
    """Scrive note in un intervallo di misure (di default sostituendo quelle che c'erano)."""
    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    new = _parse_notes(song, track, args.get("notes", []), start, end)
    slurs = _parse_slurs(song, new, args.get("slurs") or [])
    commands, warnings = note_commands(song, track, new, start, end, bool(args.get("replace", True)), slurs)
    _run(ctx, doc, commands, "Write notes")
    return {"track": track.name, "written": len(new), "slurs": len(slurs), "warnings": warnings}


def _parse_slurs(song: Song, new: list[_NewNote], specs: list) -> list[tuple[int, int]]:
    """Slur del client ({from: {bar, at, voice?, pitch?}, to: {...}}) → indici della prima e dell'ultima nota fra
    quelle scritte nella stessa chiamata. In un accordo basta la posizione (prende la nota più alta); `pitch` o
    `voice` scelgono una nota precisa. 2026-12-21, richiesta dell'utente (frasi legate del sax)."""
    if not isinstance(specs, list):
        raise ToolError("slurs: a list of {from: {bar, at}, to: {bar, at}}")

    def find(point, what: str) -> int:
        if not isinstance(point, dict):
            raise ToolError(f"{what}: an object with bar, at")
        pos = _absolute(song, point.get("bar"), point.get("at", 0), what)
        midi = parse_pitch(point["pitch"])[0] if point.get("pitch") is not None else None
        voice = point.get("voice")
        found = [i for i, n in enumerate(new) if n.start == pos and (midi is None or n.midi == midi)
                 and (voice is None or n.voice == int(voice))]
        if not found:
            raise ToolError(f"{what}: no note written at bar {point.get('bar')} at {point.get('at', 0)}")
        return max(found, key=lambda i: new[i].midi)

    out = []
    for k, spec in enumerate(specs):
        if not isinstance(spec, dict):
            raise ToolError(f"slurs[{k}]: an object with from and to")
        a, b = find(spec.get("from"), f"slurs[{k}].from"), find(spec.get("to"), f"slurs[{k}].to")
        if new[b].start <= new[a].start:
            raise ToolError(f"slurs[{k}]: the last note must come after the first")
        out.append((a, b))
    return out


def copy_bars(ctx: Context, args: dict) -> dict:
    """Copia le note di alcune misure (tutte le tracce o quelle indicate) in un altro punto, anche più volte."""
    doc = _doc(ctx)
    song = doc.song
    first, after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    dest = _bar_index(song, args.get("dest_bar"), "dest_bar")
    times = int(args.get("times", 1))
    if not 1 <= times <= 64:
        raise ToolError("times: from 1 to 64")
    refs = args.get("tracks")
    tracks = [find_track(song, r, notes_only=True) for r in refs] if refs else \
        [t for t in song.tracks if t.kind != CHORDS]
    span = after - first
    if dest < after and dest + span * times > first:
        raise ToolError("the copies would overlap the bars being copied")
    commands: list[Command] = []
    warnings: list[str] = []
    for track in tracks:
        source = [p for p in song.placed_notes(track) if start <= p.start < end]
        for k in range(times):
            d0 = dest + span * k
            d_start, d_end = song.meters.bar_start(d0), song.meters.bar_start(d0 + span)
            shift = d_start - start
            new = [_NewNote(p.start + shift, p.duration, p.midi, p.note.velocity, p.note.spelling, p.note.staccato,
                            p.note.tie_next, p.note.voice, p.note.strum) for p in source]
            # ogni copia va sul brano già cambiato dalle precedenti: i comandi si eseguono subito, in un Compound
            cmds, warns = note_commands(song, track, new, d_start, d_end, True)
            commands.append(Compound(cmds))
            for c in cmds:
                c.do(song)
            warnings += warns
    # i comandi sono già applicati per calcolare le copie successive: si annullano e si eseguono come un passo solo
    for c in reversed(commands):
        c.undo(song)
    _run(ctx, doc, commands, "Copy bars")
    return {"copied_bars": f"{first + 1}–{after}", "to": f"{dest + 1}", "times": times,
            "tracks": [t.name for t in tracks], "warnings": sorted(set(warnings))}


def clear_bars(ctx: Context, args: dict) -> dict:
    """Svuota le misure indicate di una traccia: i segmenti dentro si tolgono, quelli che sporgono si accorciano."""
    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"))
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    commands = _trim_commands(song, track, start, end)
    _run(ctx, doc, commands, "Clear bars")
    return {"track": track.name, "cleared": f"{args.get('from_bar')}–{args.get('to_bar', args.get('from_bar'))}"}


def _trim_commands(song: Song, track: Track, start: Fraction, end: Fraction) -> list[Command]:
    """Comandi che liberano [start, end) nella traccia, come Generate fa con le tracce di stile
    (core.arrange._trim_style_segments): il contenuto fuori dal tratto resta."""
    from ..core.arrange import _trim_style_segments

    removed: list = []
    resized, extra = _trim_style_segments(song, [track], [(start, end)], removed)
    commands: list[Command] = []
    if removed:
        commands.append(DeleteSegments(removed))
    commands += [ResizeSegment(s, a, b) for s, a, b in resized]
    if extra:
        commands.append(AddSegments(extra))
    return commands


# --- tracce --------------------------------------------------------------------------------------------------


def _free_channel(song: Song) -> int:
    """Primo canale MIDI libero (non il 10 della batteria); se sono tutti presi, l'1."""
    used = {t.channel for t in song.tracks}
    return next((c for c in range(1, 17) if c != DRUM_CHANNEL and c not in used), 1)


def add_track(ctx: Context, args: dict) -> dict:
    """Aggiunge una traccia in fondo: nome, strumento GM (o batteria), canale."""
    doc = _doc(ctx)
    song = doc.song
    name = str(args.get("name") or "").strip()
    if not name:
        raise ToolError("name: missing")
    drums = bool(args.get("drums", False))
    program = _program(args.get("program", 1)) if not drums else 0
    channel = int(args.get("channel") or (DRUM_CHANNEL if drums else _free_channel(song)))
    if not 1 <= channel <= 16:
        raise ToolError("channel: from 1 to 16")
    clef = {"treble": TREBLE, "bass": BASS}.get(str(args.get("clef", "")).lower())
    if clef is None:  # chiave di basso per bassi, contrabbasso, violoncello e tuba; altrimenti violino
        clef = BASS if not drums and (32 <= program <= 39 or program in (42, 43, 58)) else TREBLE
    track = Track(name, GMInstrument(program, percussion=drums), clef, channel=channel)
    _run(ctx, doc, [AddTrack(track, len(song.tracks))], "Add track")
    return {"id": track.id, "number": len(song.tracks), "name": name, "channel": channel,
            "instrument": _instrument_text(track)}


def set_track(ctx: Context, args: dict) -> dict:
    """Cambia nome, strumento, canale o chiave di una traccia."""
    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    commands: list[Command] = []
    if args.get("name"):
        commands.append(SetAttribute(track, "name", str(args["name"]).strip()))
    if "program" in args or "drums" in args:
        drums = bool(args.get("drums", track.instrument.is_percussion))
        program = _program(args.get("program", getattr(track.instrument, "program", 0) + 1)) if not drums else 0
        commands.append(SetAttribute(track, "instrument", GMInstrument(program, percussion=drums)))
    if args.get("channel") is not None:
        channel = int(args["channel"])
        if not 1 <= channel <= 16:
            raise ToolError("channel: from 1 to 16")
        commands.append(SetAttribute(track, "channel", channel))
    if args.get("clef"):
        clef = {"treble": TREBLE, "bass": BASS}.get(str(args["clef"]).lower())
        if clef is None:
            raise ToolError("clef: treble or bass")
        commands.append(SetAttribute(track, "clef", clef))
    if not commands:
        raise ToolError("nothing to change: give name, program, drums, channel or clef")
    _run(ctx, doc, commands, "Track properties")
    return {"track": track.name, "channel": track.channel, "instrument": _instrument_text(track)}


def set_mute_solo(ctx: Context, args: dict) -> dict:
    """Mute e Solo di una traccia, come i pulsanti M e S: agiscono subito sul play e non entrano in Ctrl+Z.
    Solo è esclusivo (spegne il Solo delle altre); il Solo della traccia accordi è la sua Preview.
    2026-12-21, richiesta dell'utente: mancava, il client non poteva mettere in muto una traccia."""
    doc = _doc(ctx)
    track = find_track(doc.song, args.get("track"))
    mute, solo = args.get("mute"), args.get("solo")
    if mute is None and solo is None:
        raise ToolError("nothing to change: give mute and/or solo (true or false)")
    mute = None if mute is None else bool(mute)
    solo = None if solo is None else bool(solo)
    if ctx.set_listen is not None:
        ctx.set_listen(track, mute, solo)
    else:  # senza finestra (test): le stesse regole della scheda Tracks
        if mute is not None:
            track.mute = mute
        if solo is not None:
            for t in doc.song.tracks:
                t.solo = False if solo else t.solo
            track.solo = solo
        doc.touch()  # si salva nel progetto, fuori da Ctrl+Z; la sessione aggiorna le tracce silenziate
    ctx.message(f"MCP: {track.name} mute {'on' if track.mute else 'off'}, solo {'on' if track.solo else 'off'}")
    return {"track": track.name, "mute": track.mute, "solo": track.solo}


def delete_track(ctx: Context, args: dict) -> dict:
    """Elimina una traccia con i suoi segmenti."""
    doc = _doc(ctx)
    track = find_track(doc.song, args.get("track"))
    _run(ctx, doc, [DeleteTrack(track)], "Delete track")
    return {"deleted": track.name}


# --- accordi e stili -----------------------------------------------------------------------------------------


def set_chords(ctx: Context, args: dict) -> dict:
    """Scrive gli accordi di un tratto nella traccia accordi (creata se manca): un segmento nuovo copre
    from_bar–to_bar al posto di quello che c'era, con stile, sezione e fill per Generate."""
    doc = _doc(ctx)
    song = doc.song
    first, after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    chords = args.get("chords")
    if not isinstance(chords, list) or not chords:
        raise ToolError("chords: a list of {bar, at, chord}")
    events = []
    for i, c in enumerate(chords):
        what = f"chords[{i}]"
        if not isinstance(c, dict):
            raise ToolError(f"{what}: must be an object with bar, at, chord")
        pos = _absolute(song, c.get("bar"), c.get("at", 0), what)
        if not start <= pos < end:
            raise ToolError(f"{what}: bar {c.get('bar')} is outside from_bar–to_bar")
        root, kind, bass = parse_chord(c.get("chord", ""))
        events.append(ChordEvent(pos - start, root, kind, bass))
    commands, seg = _chord_segment_commands(song, args, first, after, start, end, events)
    _run(ctx, doc, commands, "Set chords")
    return {"chords": len(events), "bars": f"{first + 1}–{after}", "style": seg.style, "section": seg.section,
            "fill": seg.fill}


def _chord_segment_commands(song: Song, args: dict, first: int, after: int, start: Fraction, end: Fraction,
                            events: list) -> tuple[list[Command], Segment]:
    """Comandi che mettono gli accordi `events` (posizioni dall'inizio del tratto) in un segmento nuovo della traccia
    accordi su [start, end), al posto di quello che c'era; stile, sezione, fill ed etichetta da `args`.
    2026-12-21: estratto da set_chords, serve anche a detect_chords."""
    events = sorted(events, key=lambda e: e.pos)
    commands: list[Command] = []
    track = song.chord_track
    if track is None:
        # brano senza traccia accordi: si crea in cima, con la Preview su un canale libero da 1 a 8
        used = {t.channel for t in song.tracks}
        channel = next((c for c in range(1, 9) if c not in used), 8)
        track = Track("Chords", kind=CHORDS, channel=channel)
        commands.append(AddTrack(track, 0))
    else:
        commands += _trim_commands(song, track, start, end)
    style = args.get("style")
    if style is None:  # di default lo stile del segmento che c'era lì, o il primo del brano
        before = next((s.style for s in track.segments if song.segment_span(s)[0] <= start < song.segment_span(s)[1]
                       and s.style), "")
        style = before or (track.styles[0] if track.styles else "")
    style = str(style)
    if style:
        style = _check_style(style)
        if style not in track.styles:
            commands.append(SetAttribute(track, "styles", list(track.styles) + [style], "Song styles"))
    group = Group(str(args.get("label") or "Chords"), after - first, [], chord_events=events)
    seg = Segment(group.id, first, end - start, label=str(args.get("label") or ""), style=style,
                  section=str(args.get("section") or ""), fill=str(args.get("fill") or ""))
    commands.append(AddSegments([(track, seg, group)]))
    return commands, seg


def _check_style(path: str) -> str:
    """Percorso di uno stile esistente (.sty, .prs, .sst, .fps, .bcs o .stile), assoluto."""
    from ..importer.style import is_style

    p = Path(path).expanduser()
    if not p.is_file():
        raise ToolError(f"style file not found: {path}")
    if p.suffix.lower() != ".stile" and not is_style(p):
        raise ToolError(f"not a style file: {path}")
    return str(p.resolve())


def list_styles(ctx: Context, args: dict) -> dict:
    """Gli stili del brano (o quello indicato) con le loro sezioni e la durata in misure."""
    from ..importer.style import style_sections

    song = _doc(ctx).song
    paths = [_check_style(str(args["path"]))] if args.get("path") else \
        (list(song.chord_track.styles) if song.chord_track else [])
    out = []
    for path in paths:
        try:
            sections = [{"name": n, "bars": b} for n, b in style_sections(path)]
        except Exception as exc:  # noqa: BLE001 — stile illeggibile: lo si dice
            sections, path = [], f"{path} (unreadable: {exc})"
        out.append({"path": path, "sections": sections})
    return {"styles": out}


def add_style(ctx: Context, args: dict) -> dict:
    """Aggiunge uno stile al brano (Song Styles della traccia accordi)."""
    doc = _doc(ctx)
    track = doc.song.chord_track
    if track is None:
        raise ToolError("the song has no chord track yet: write chords first with set_chords")
    path = _check_style(str(args.get("path") or ""))
    if path not in track.styles:
        _run(ctx, doc, [SetAttribute(track, "styles", list(track.styles) + [path], "Song styles")], "Add style")
    return list_styles(ctx, {"path": path})


def generate_style(ctx: Context, args: dict) -> dict:
    """Genera l'accompagnamento dello stile dai segmenti della traccia accordi (tutti o quelli che toccano
    from_bar–to_bar), come Track › Generate."""
    from ..core.arrange import generation_command
    from ..importer.style import load_style_data

    doc = _doc(ctx)
    song = doc.song
    track = song.chord_track
    if track is None:
        raise ToolError("the song has no chord track: write chords first with set_chords")
    segments = list(track.segments)
    if args.get("from_bar") is not None:
        _f, _a, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
        segments = [s for s in segments if song.segment_span(s)[0] < end and song.segment_span(s)[1] > start]
    if not segments:
        raise ToolError("no chord segments in those bars")
    command, warnings = generation_command(song, segments, load_style_data)
    if command is not None:
        _run(ctx, doc, [command], "Generate style")
    return {"generated": len(segments) - len(warnings) if command is not None else 0, "warnings": warnings}


# --- brano ---------------------------------------------------------------------------------------------------


def set_song(ctx: Context, args: dict) -> dict:
    """Titolo, tempo, tonalità e metro: dall'inizio o da una misura (cambio di tempo/tonalità/metro lì)."""
    doc = _doc(ctx)
    song = doc.song
    bar = _bar_index(song, args.get("bar", 1))
    commands: list[Command] = []
    if args.get("title"):
        commands.append(SetAttribute(song, "title", str(args["title"]).strip()))
    tempos, meters, keys = copy.deepcopy(song.tempos), copy.deepcopy(song.meters), copy.deepcopy(song.keys)
    changed = False
    if args.get("tempo") is not None:
        bpm = float(args["tempo"])
        if not 10 <= bpm <= 400:
            raise ToolError("tempo: from 10 to 400 BPM")
        tempos.set(song.meters.bar_start(bar), bpm)
        changed = True
    if args.get("time_signature"):
        try:
            num, den = (int(x) for x in str(args["time_signature"]).split("/"))
        except ValueError:
            raise ToolError("time_signature: like \"4/4\" or \"6/8\"") from None
        if not (1 <= num <= 32 and den in (1, 2, 4, 8, 16, 32)):
            raise ToolError("time_signature: numerator 1–32, denominator 1, 2, 4, 8, 16 or 32")
        meters.set(bar, TimeSignature(num, den))
        changed = True
    if args.get("key"):
        try:
            key = Key.parse(str(args["key"]))
        except (ValueError, KeyError, IndexError):
            raise ToolError("key: like \"C\", \"F#\", \"Bb\", \"Am\", \"C#m\"") from None
        keys.set(bar, key)
        changed = True
    if changed:
        commands.append(SetSongTables(tempos, meters, keys))
    if not commands:
        raise ToolError("nothing to change: give title, tempo, key or time_signature")
    _run(ctx, doc, commands, "Song parameters")
    return {"title": song.title, "tempo": song.tempos.at(song.meters.bar_start(bar)),
            "key": str(song.keys.at(bar)), "time_signature": str(song.meters.at(bar)), "bar": bar + 1}


def set_volume(ctx: Context, args: dict) -> dict:
    """Volume (CC7) di una traccia dall'inizio di una misura, come il Write del mixer."""
    from ..core.mixer import write_volumes

    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    bar = _bar_index(song, args.get("bar", 1))
    value = int(args.get("value", 100))
    if not 0 <= value <= 127:
        raise ToolError("value: volume goes from 0 to 127")
    command = write_volumes(song, {track.id: {bar: value}})
    if command is not None:
        _run(ctx, doc, [command], "Volume")
    return {"track": track.name, "bar": bar + 1, "volume": value}


# --- play ----------------------------------------------------------------------------------------------------


def _transport(ctx: Context):
    if ctx.transport is None:
        raise ToolError("playback is not available")
    return ctx.transport


def play(ctx: Context, args: dict) -> dict:
    """Play dalla misura indicata (o da dove sta il play)."""
    song = _doc(ctx).song
    transport = _transport(ctx)
    if args.get("bar") is not None:
        bar = _bar_index(song, args["bar"])
        transport.seek(song.tempos.seconds(song.meters.bar_start(bar)))
    transport.set_loop(None)
    if transport.state is not State.PLAYING:
        transport.play()
    return _playback(ctx, song)


def stop(ctx: Context, args: dict) -> dict:
    """Ferma il play (pausa: resta dove si è fermato)."""
    song = _doc(ctx).song
    transport = _transport(ctx)
    transport.pause()
    return _playback(ctx, song)


def go_to_bar(ctx: Context, args: dict) -> dict:
    """Porta il play all'inizio di una misura (suonando o fermo)."""
    song = _doc(ctx).song
    transport = _transport(ctx)
    bar = _bar_index(song, args.get("bar"))
    transport.seek(song.tempos.seconds(song.meters.bar_start(bar)))
    return _playback(ctx, song)


def undo(ctx: Context, args: dict) -> dict:
    """Edit › Undo: annulla l'ultima modifica (anche fatta a mano)."""
    doc = _doc(ctx)
    if not doc.can_undo:
        raise ToolError("nothing to undo")
    label = doc._undo[-1].label
    doc.undo()
    ctx.message(f"MCP: undo {label}")
    return {"undone": label}


def redo(ctx: Context, args: dict) -> dict:
    """Edit › Redo: rifà l'ultima modifica annullata."""
    doc = _doc(ctx)
    if not doc.can_redo:
        raise ToolError("nothing to redo")
    label = doc._redo[-1].label
    doc.redo()
    ctx.message(f"MCP: redo {label}")
    return {"redone": label}


def _run(ctx: Context, doc: Document, commands: list[Command], label: str) -> None:
    """Esegue i comandi come un passo di Ctrl+Z ("MCP: …") e lo dice nella riga di stato."""
    if not commands:
        return
    doc.execute(Compound(commands, f"MCP: {label}"))
    ctx.message(f"MCP: {label}")


# --- modifiche delle note (2026-12-21, richiesta dell'utente) ------------------------------------------------


def transpose_notes(ctx: Context, args: dict) -> dict:
    """Traspone le note che iniziano nelle misure indicate: di semitoni o di gradi della scala della tonalità."""
    from ..core.key import diatonic_shift

    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    semitones, steps = args.get("semitones"), args.get("steps")
    if (semitones is None) == (steps is None):
        raise ToolError("give either semitones or steps (degrees of the key's scale)")
    changes = []
    for p in _notes_in(song, track, start, end):
        if semitones is not None:
            new = p.midi + int(semitones)
        else:  # gradi della scala della tonalità in vigore in quella misura
            new = diatonic_shift(p.midi, song.keys.at(song.meters.bar_at(p.start)), int(steps))
        if not 0 <= new <= 127:
            raise ToolError(f"a note at bar {song.meters.bar_at(p.start) + 1} would go outside the MIDI range")
        changes.append((song.groups[p.segment.group_id], p.note, {"midi": p.note.midi + new - p.midi,
                                                                  "spelling": None}))
    _run(ctx, doc, [EditNotes(changes)] if changes else [], "Transpose")
    return {"track": track.name, "notes": len(changes)}


_GRIDS = {"1/4": Fraction(1, 4), "1/8": Fraction(1, 8), "1/16": Fraction(1, 16), "1/32": Fraction(1, 32),
          "1/8 triplet": Fraction(1, 12), "1/16 triplet": Fraction(1, 24), "1/4 dotted": Fraction(3, 8),
          "1/8 dotted": Fraction(3, 16)}


def quantize_notes(ctx: Context, args: dict) -> dict:
    """Allinea inizio (e durata) delle note a una griglia, come la Quantize dell'editor (core.quantize)."""
    from ..core.quantize import START, START_END, START_LENGTH, quantize_span

    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    grid = str(args.get("grid", "1/16"))
    step = _GRIDS.get(grid) or _fraction(grid, "grid")
    if step <= 0:
        raise ToolError("grid: must be longer than 0")
    mode = {"start": START, "start+length": START_LENGTH, "start+end": START_END}.get(
        str(args.get("mode", "start+length")))
    if mode is None:
        raise ToolError("mode: start, start+length or start+end")
    changes = []
    for p in _notes_in(song, track, start, end):
        a, b = quantize_span(p.start, p.start + p.duration, step, song.meters, mode)
        origin = song.segment_span(p.segment)[0]
        a = max(a, origin)  # non prima dell'inizio del segmento (la nota sparirebbe)
        changes.append((song.groups[p.segment.group_id], p.note,
                        {"start": a - origin + p.segment.trim, "duration": max(b - a, step)}))
    _run(ctx, doc, [EditNotes(changes)] if changes else [], "Quantize")
    return {"track": track.name, "notes": len(changes), "grid": grid}


def set_velocity(ctx: Context, args: dict) -> dict:
    """Velocity delle note di un tratto: un valore fisso, o da `value` a `end_value` (crescendo/diminuendo), più
    una variazione casuale di ±`humanize` per suonare meno meccanico."""
    import random

    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    notes = _notes_in(song, track, start, end)
    first = args.get("value")
    last = args.get("end_value", first)
    humanize = int(args.get("humanize", 0))
    if first is None and not humanize:
        raise ToolError("give value (and end_value for a crescendo/diminuendo) or humanize")
    if not 0 <= humanize <= 40:
        raise ToolError("humanize: from 0 to 40")
    rng = random.Random(len(notes) * 7919 + humanize)  # stesso risultato a ogni chiamata uguale
    changes = []
    for p in notes:
        if first is None:
            value = p.note.velocity
        else:  # crescendo/diminuendo lineare sulla posizione nel tratto
            t = (p.start - start) / (end - start)
            value = round(int(first) + (int(last) - int(first)) * t)
        value += rng.randint(-humanize, humanize) if humanize else 0
        changes.append((song.groups[p.segment.group_id], p.note, {"velocity": max(1, min(127, value))}))
    _run(ctx, doc, [EditNotes(changes)] if changes else [], "Velocity")
    return {"track": track.name, "notes": len(changes)}


# --- segmenti e tracce (2026-12-21) --------------------------------------------------------------------------


def _find_segment(song: Song, args: dict) -> tuple[Track, Segment]:
    """Segmento per id (da get_song), oppure per traccia + misura (quello che copre l'inizio della misura)."""
    seg_id = args.get("segment")
    if seg_id:
        for track in song.tracks:
            for seg in track.segments:
                if seg.id == str(seg_id):
                    return track, seg
        raise ToolError(f"segment {seg_id!r} not found (ids are in get_song)")
    if args.get("track") is None or args.get("bar") is None:
        raise ToolError("give segment (its id from get_song) or track and bar")
    track = find_track(song, args["track"])
    pos = song.meters.bar_start(_bar_index(song, args["bar"]))
    for seg in track.segments:
        a, b = song.segment_span(seg)
        if a <= pos < b:
            return track, seg
    raise ToolError(f"track {track.name} has no segment at bar {args['bar']}")


def set_segment(ctx: Context, args: dict) -> dict:
    """Etichetta, trasposizione e posizione (misura, anche su un'altra traccia) di un segmento."""
    doc = _doc(ctx)
    song = doc.song
    track, seg = _find_segment(song, args)
    commands: list[Command] = []
    if args.get("label") is not None:
        commands.append(SetAttribute(seg, "label", str(args["label"])))
    if args.get("transpose") is not None:
        transpose = int(args["transpose"])
        if not -48 <= transpose <= 48:
            raise ToolError("transpose: from -48 to 48 semitones")
        commands.append(SetAttribute(seg, "transpose", transpose))
    if args.get("move_to_bar") is not None or args.get("to_track") is not None:
        dest = find_track(song, args["to_track"]) if args.get("to_track") is not None else track
        if (dest.kind == CHORDS) != (track.kind == CHORDS):
            raise ToolError("chord segments stay on the chord track, note segments on note tracks")
        bar = _bar_index(song, args["move_to_bar"], "move_to_bar") if args.get("move_to_bar") is not None \
            else seg.start_bar
        moves = [(seg, track, dest, bar, Fraction(0) if args.get("move_to_bar") is not None else seg.offset)]
        if not MoveSegments.fits(song, moves):
            raise ToolError("there is another segment in the way at the destination")
        commands.append(MoveSegments(moves))
    if not commands:
        raise ToolError("nothing to change: give label, transpose, move_to_bar or to_track")
    _run(ctx, doc, commands, "Segment")
    start, end = song.segment_span(seg)
    return {"segment": seg.id, "label": seg.label, "transpose": seg.transpose, "start": _where(song, start),
            "end": _where(song, end)}


def duplicate_segment(ctx: Context, args: dict) -> dict:
    """Ripete un segmento a partire da una misura (di default subito dopo di lui), una o più volte di fila: come
    clone (copia collegata, stesse note) o come copia indipendente."""
    doc = _doc(ctx)
    song = doc.song
    track, seg = _find_segment(song, args)
    start, end = song.segment_span(seg)
    times = int(args.get("times", 1))
    if not 1 <= times <= 64:
        raise ToolError("times: from 1 to 64")
    linked = bool(args.get("linked", True))
    first = song.meters.bar_start(_bar_index(song, args["dest_bar"], "dest_bar")) if args.get("dest_bar") \
        else end
    items = []
    for k in range(times):
        bar, offset = song.split_position(first + (end - start) * k)
        if linked:  # clone dell'originale: stesso gruppo (le copie di un clone sono cloni dell'originale)
            group = song.groups[seg.group_id]
            copy_seg = Segment(seg.group_id, bar, seg.length, seg.transpose, offset, seg.trim, seg.label,
                               clone_of=seg.clone_of or seg.id, **seg.arrangement())
        else:  # copia indipendente: gruppo nuovo con note nuove
            group = song.groups[seg.group_id].copy()
            copy_seg = Segment(group.id, bar, seg.length, seg.transpose, offset, seg.trim, seg.label,
                               **seg.arrangement())
        items.append((track, copy_seg, group))
    if not AddSegments.fits(song, items):
        raise ToolError("not enough room: there are other segments where the copies would go")
    _run(ctx, doc, [AddSegments(items)], "Duplicate segment")
    return {"copies": [{"segment": s.id, "start": _where(song, song.segment_span(s)[0])} for _t, s, _g in items],
            "linked": linked}


def delete_segment(ctx: Context, args: dict) -> dict:
    """Elimina un segmento (il suo gruppo resta finché lo usa un clone)."""
    doc = _doc(ctx)
    track, seg = _find_segment(doc.song, args)
    _run(ctx, doc, [DeleteSegments([(track, seg)])], "Delete segment")
    return {"deleted": seg.id, "track": track.name}


def move_track(ctx: Context, args: dict) -> dict:
    """Sposta una traccia in un'altra posizione (da 1) nella scheda Tracks."""
    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"))
    position = int(args.get("position", 0))
    if not 1 <= position <= len(song.tracks):
        raise ToolError(f"position: from 1 to {len(song.tracks)}")
    _run(ctx, doc, [MoveTrack(track, position - 1)], "Reorder tracks")
    return {"tracks": [t.name for t in song.tracks]}


def duplicate_track(ctx: Context, args: dict) -> dict:
    """Traccia vuota con le stesse impostazioni (strumento, canale, suoni, chiave, velocity), sotto l'originale:
    come Track › Duplicate Track (no segments)."""
    doc = _doc(ctx)
    song = doc.song
    current = find_track(song, args.get("track"), notes_only=True)
    name = str(args.get("name") or "").strip()
    if not name:  # "Nome (2)", "Nome (3)"… il primo libero
        names = {t.name for t in song.tracks}
        n = 2
        while f"{current.name} ({n})" in names:
            n += 1
        name = f"{current.name} ({n})"
    track = Track(name, current.instrument, current.clef, channel=current.channel, velocity=current.velocity,
                  sounds=dict(current.sounds))
    _run(ctx, doc, [AddTrack(track, song.tracks.index(current) + 1)], "Duplicate track")
    return {"id": track.id, "name": name, "number": song.tracks.index(track) + 1}


# --- controller ed eventi (2026-12-21) -----------------------------------------------------------------------

CONTROLLERS = {"modulation": 1, "breath": 2, "volume": 7, "pan": 10, "expression": 11, "sustain": 64,
               "reverb": 91, "chorus": 93}
CC_LABELS = {v: k for k, v in CONTROLLERS.items()}


def _controller(value) -> int:
    """Controller per nome ("pan", "reverb"…) o numero 0–127."""
    if isinstance(value, str) and value.strip().lower() in CONTROLLERS:
        return CONTROLLERS[value.strip().lower()]
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"controller: a number 0–127 or one of {', '.join(CONTROLLERS)}") from None
    if not 0 <= number <= 127:
        raise ToolError("controller: from 0 to 127")
    return number


def control_commands(song: Song, track: Track, number: int, points: list[tuple[Fraction, int]],
                     clear: tuple[Fraction, Fraction] | None, kind: str = CC) -> list[Command]:
    """Comandi che scrivono i CC `number` nei punti `points` (posizione assoluta, valore); con `clear` tolgono prima
    quelli dello stesso controller in quel tratto. Dove la traccia non ha segmenti ne crea (`cover`).
    Con kind=BEND scrive il pitch bend (`number` 0, valore -8192…8191; 2026-12-21)."""

    def same(e) -> bool:  # stesso controller (il pitch bend non ha numero)
        return e.kind == kind and (kind != CC or e.number == number)

    if not points and clear is None:
        return []
    start = min([p for p, _v in points] + ([clear[0]] if clear else []))
    end = max([p + Fraction(1, 64) for p, _v in points] + ([clear[1]] if clear else []))
    place = cover(song, track, [(p, p) for p, _v in points], start, end)
    edited: dict[str, list] = {}  # id del gruppo → eventi in lavorazione
    groups: dict[str, Group] = {}

    def events_of(seg: Segment, group: Group) -> list:
        groups[group.id] = group
        return edited.setdefault(group.id, list(group.events))

    if clear is not None:  # via i CC di quel controller nel tratto, segmento per segmento
        for seg, a, b in place.targets:
            if b <= clear[0] or a >= clear[1] or seg.id in place.groups:
                continue
            group = song.groups[seg.group_id]
            current = events_of(seg, group)
            current[:] = [e for e in current if not (same(e) and clear[0] <= a + e.start - seg.trim < clear[1])]
    for pos, value in points:
        seg, group, a, _b = place.at(song, pos)
        rel = pos - a + seg.trim
        current = events_of(seg, group)
        # nello stesso punto un CC dello stesso controller si sostituisce
        current[:] = [e for e in current if not (same(e) and e.start == rel)]
        current.append(ControlEvent(rel, kind, number, value))
        current.sort(key=lambda e: e.start)
    for group in place.groups.values():  # i gruppi nuovi entrano già con i loro eventi
        group.events = edited.pop(group.id, [])
    commands: list[Command] = [SetAttribute(groups[gid], "events", evs) for gid, evs in edited.items()
                               if evs != groups[gid].events]
    if place.added:
        commands.append(AddSegments(place.added))
    return commands


def set_controller(ctx: Context, args: dict) -> dict:
    """Un controller (pan, riverbero, chorus, modulazione, sustain, expression o un numero) in un punto."""
    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    number = _controller(args.get("controller"))
    pos = _absolute(song, args.get("bar", 1), args.get("at", 0), "position")
    value = int(args.get("value", 64))
    if not 0 <= value <= 127:
        raise ToolError("value: from 0 to 127")
    if args.get("to_bar") is None:  # un punto solo
        _run(ctx, doc, control_commands(song, track, number, [(pos, value)], None), "Controller")
        return {"track": track.name, "controller": number, "value": value, **_where(song, pos)}
    # 2026-12-21: rampa da (bar, at, value) a (to_bar, to_at, end_value), es. lo swell dell'expression su una nota
    # lunga; i CC dello stesso controller nel tratto si tolgono
    end = _absolute(song, args.get("to_bar"), args.get("to_at", 0), "end")
    end_value = int(args.get("end_value", value))
    if end <= pos:
        raise ToolError("the end (to_bar, to_at) must come after the start (bar, at)")
    if not 0 <= end_value <= 127:
        raise ToolError("end_value: from 0 to 127")
    points = [(p, round(v)) for p, v in ramp_points(pos, end, value, end_value, _step(args, "1/32"),
                                                     str(args.get("shape", "linear")))]
    _run(ctx, doc, control_commands(song, track, number, points, (pos, end + Fraction(1, 1024))), "Controller ramp")
    return {"track": track.name, "controller": number, "points": len(points), "from": value, "to": end_value}


def fade(ctx: Context, args: dict) -> dict:
    """Fade in/out con l'Expression (CC11) da from_bar a to_bar: una rampa da `start_value` a `end_value`, un CC ogni
    `step`; i CC11 che c'erano nel tratto si tolgono. Decisione dell'utente (2026-11-25, dev/TODO.md): i fade in CC11,
    il volume (CC7) resta del mixer."""
    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    direction = str(args.get("direction", "out"))
    if direction not in ("in", "out"):
        raise ToolError("direction: in or out")
    a = int(args.get("start_value", 0 if direction == "in" else 127))
    b = int(args.get("end_value", 127 if direction == "in" else 0))
    if not (0 <= a <= 127 and 0 <= b <= 127):
        raise ToolError("start_value and end_value: from 0 to 127")
    step = _step(args, "1/8")
    # rampa (2026-12-21: con ramp_points e la forma); l'ultimo punto, un passo prima della fine, ha già il valore finale
    points = [(p, round(v)) for p, v in ramp_points(start, end - step, a, b, step, str(args.get("shape", "linear")))]
    _run(ctx, doc, control_commands(song, track, 11, points, (start, end)), f"Fade {direction}")
    return {"track": track.name, "points": len(points), "from": a, "to": b}


def read_events(ctx: Context, args: dict) -> dict:
    """I controller, il pitch bend e l'aftertouch di una traccia in un tratto, come li elenca l'Event Editor."""
    song = _doc(ctx).song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar", 1), args.get("to_bar", song.bar_count))
    out = []
    for pos, e in song.placed_events(track):
        if start <= pos < end:
            item = {**_where(song, pos), "type": e.kind, "value": e.value}
            if e.kind == CC:
                item["controller"] = e.number
                if e.number in CC_LABELS:
                    item["name"] = CC_LABELS[e.number]
            elif e.kind == POLY_PRESSURE:
                item["key"] = e.number
            out.append(item)
    return {"track": track.name, "events": out}


# --- espressione: rampe, pitch bend, vibrato (2026-12-21, richiesta dell'utente dalla prova sul sax) ---------

_SHAPES = ("linear", "exp", "log")


def ramp_points(start: Fraction, end: Fraction, a: float, b: float, step: Fraction, shape: str = "linear",
                last: bool = True) -> list[tuple[Fraction, float]]:
    """Punti di una rampa da `a` (in `start`) a `b` (in `end`), uno ogni `step`; con `last` c'è anche il punto finale
    esattamente in `end`. shape: linear; exp (parte piano e accelera, buono per crescendo e swell); log (parte veloce e
    rallenta, buono per diminuendo e fall)."""
    if shape not in _SHAPES:
        raise ToolError(f"shape: one of {', '.join(_SHAPES)}")
    points, pos = [], start
    while pos < end:  # un punto ogni step, l'ultimo prima di `end`
        t = float((pos - start) / (end - start))
        t = t * t if shape == "exp" else 1 - (1 - t) * (1 - t) if shape == "log" else t
        points.append((pos, a + (b - a) * t))
        pos += step
    if last:
        points.append((end, float(b)))
    return points


def _step(args: dict, default: str) -> Fraction:
    """Passo fra due punti di una rampa, da 1/128 a 1 semibreve."""
    step = _fraction(args.get("step", default), "step")
    if not Fraction(1, 128) <= step <= Fraction(1):
        raise ToolError("step: from 1/128 to 1")
    return step


def _bend_value(value, unit: str, bend_range: float) -> int:
    """Valore del pitch bend: in semitoni (convertiti con l'estensione della ruota, di solito ±2) o grezzo
    -8192…8191."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ToolError("value: a number") from None
    if unit == "raw":
        raw = round(number)
    else:
        if abs(number) > bend_range:
            raise ToolError(f"value: {number} semitones is beyond the bend range (±{bend_range:g})")
        raw = round(number / bend_range * 8192)
    return max(-8192, min(8191, raw))


def set_pitch_bend(ctx: Context, args: dict) -> dict:
    """Pitch bend di una traccia: punti singoli e/o una rampa (scoop, fall, bending), in semitoni o grezzi; i bend che
    c'erano nel tratto della rampa si tolgono; con `reset` la ruota torna a 0 alla fine."""
    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    unit = str(args.get("unit", "semitones"))
    if unit not in ("semitones", "raw"):
        raise ToolError("unit: semitones or raw")
    bend_range = float(args.get("range", 2))
    if not 0 < bend_range <= 24:
        raise ToolError("range: from 0 to 24 semitones (the synth's bend range, usually 2)")
    points: list[tuple[Fraction, int]] = []
    clear = None
    for i, p in enumerate(args.get("points") or []):  # punti singoli
        if not isinstance(p, dict):
            raise ToolError(f"points[{i}]: an object with bar, at, value")
        points.append((_absolute(song, p.get("bar"), p.get("at", 0), f"points[{i}]"),
                       _bend_value(p.get("value"), unit, bend_range)))
    ramp = args.get("ramp")
    if ramp is not None:  # rampa da-a: un punto ogni step
        if not isinstance(ramp, dict) or not isinstance(ramp.get("from"), dict) or not isinstance(ramp.get("to"), dict):
            raise ToolError("ramp: {from: {bar, at, value}, to: {bar, at, value}, step, shape}")
        a, b = ramp["from"], ramp["to"]
        start = _absolute(song, a.get("bar"), a.get("at", 0), "ramp.from")
        end = _absolute(song, b.get("bar"), b.get("at", 0), "ramp.to")
        if end <= start:
            raise ToolError("ramp: to must come after from")
        va, vb = _bend_value(a.get("value"), unit, bend_range), _bend_value(b.get("value"), unit, bend_range)
        points += [(pos, round(v)) for pos, v in ramp_points(start, end, va, vb, _step(ramp, "1/64"),
                                                               str(ramp.get("shape", "linear")))]
        clear = (start, end + Fraction(1, 1024))  # anche il punto finale esatto
    if not points:
        raise ToolError("give points and/or ramp")
    reset = args.get("reset")
    if reset:  # ruota a 0: in un punto dato, oppure 1/64 dopo l'ultimo punto
        last = max(p for p, _v in points)
        at = _absolute(song, reset.get("bar"), reset.get("at", 0), "reset") if isinstance(reset, dict) \
            else last + Fraction(1, 64)
        points.append((at, 0))
    _run(ctx, doc, control_commands(song, track, 0, points, clear, kind=BEND), "Pitch bend")
    return {"track": track.name, "points": len(points)}


def vibrato(ctx: Context, args: dict) -> dict:
    """Vibrato da un punto a un altro: un'oscillazione di pitch bend (profondità in semitoni, `rate` oscillazioni al
    secondo) che cresce nel primo tratto (`delay`, frazione della durata) e finisce con la ruota a 0. Con
    mode=modulation scrive invece una rampa del CC1 (il vibrato del suono, se il SoundFont lo prevede)."""
    import math

    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    start = _absolute(song, args.get("bar"), args.get("at", 0), "start")
    end = _absolute(song, args.get("to_bar"), args.get("to_at", 0), "end")
    if end <= start:
        raise ToolError("the end (to_bar, to_at) must come after the start (bar, at)")
    delay = float(args.get("delay", 0.3))
    if not 0 <= delay < 1:
        raise ToolError("delay: from 0 to 0.9 (part of the length where the vibrato grows)")
    mode = str(args.get("mode", "bend"))
    if mode == "modulation":  # CC1 da 0 fino alla profondità, nel tratto del delay; poi resta; a 0 alla fine
        depth = int(args.get("depth", 64))
        if not 0 <= depth <= 127:
            raise ToolError("depth: from 0 to 127 with mode modulation")
        grow = start + (end - start) * Fraction(delay).limit_denominator(100)
        points = [(p, round(v)) for p, v in ramp_points(start, max(grow, start + Fraction(1, 64)), 0, depth,
                                                          Fraction(1, 32), "exp")]
        points.append((end, 0))
        _run(ctx, doc, control_commands(song, track, 1, points, (start, end + Fraction(1, 1024))), "Vibrato")
        return {"track": track.name, "mode": mode, "points": len(points)}
    if mode != "bend":
        raise ToolError("mode: bend or modulation")
    depth = float(args.get("depth", 0.3))
    rate = float(args.get("rate", 5.5))
    bend_range = float(args.get("range", 2))
    if not 0 < depth <= bend_range:
        raise ToolError(f"depth: from 0 to the bend range ({bend_range:g} semitones)")
    if not 1 <= rate <= 12:
        raise ToolError("rate: from 1 to 12 oscillations per second")
    t0, t1 = song.tempos.seconds(start), song.tempos.seconds(end)
    count = max(int((t1 - t0) * rate * 12), 2)  # 12 punti per oscillazione
    points, seen = [], set()
    for k in range(count):  # sinusoide nel tempo reale (secondi), con l'ampiezza che cresce nel tratto del delay
        t = t0 + (t1 - t0) * k / count
        pos = song.tempos.position(t)
        pos = Fraction(round(pos * 512), 512)  # posizioni leggibili: 1/512 di semibreve
        if pos in seen or not start <= pos < end:
            continue
        seen.add(pos)
        grow = min((t - t0) / ((t1 - t0) * delay), 1.0) if delay else 1.0
        semis = depth * grow * math.sin(2 * math.pi * rate * (t - t0))
        points.append((pos, _bend_value(semis, "semitones", bend_range)))
    points.append((end, 0))  # ruota a 0
    _run(ctx, doc, control_commands(song, track, 0, points, (start, end + Fraction(1, 1024)), kind=BEND), "Vibrato")
    return {"track": track.name, "mode": mode, "points": len(points)}


# --- ascolto e vista (2026-12-21) ----------------------------------------------------------------------------


def play_loop(ctx: Context, args: dict) -> dict:
    """Play in loop su from_bar–to_bar, finché non si ferma (stop) o si suona senza loop (play)."""
    song = _doc(ctx).song
    transport = _transport(ctx)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    loop = (song.tempos.seconds(start), song.tempos.seconds(end))
    if ctx.loop is not None:  # dalla finestra: anche il pulsante Loop della toolbar lo mostra
        ctx.loop(loop)
    else:
        transport.set_loop(loop)
        if transport.state is not State.PLAYING:
            transport.play()
    if not loop[0] <= transport.position < loop[1]:
        transport.seek(loop[0])
    return {**_playback(ctx, song), "loop": f"{_first + 1}–{_after}"}


def show(ctx: Context, args: dict) -> dict:
    """Apre la griglia (piano roll) o la partitura di una traccia sulle misure indicate, per far vedere all'utente."""
    song = _doc(ctx).song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    view = str(args.get("view", "score"))
    if view not in ("grid", "score"):
        raise ToolError("view: grid or score")
    segments = [s for s in track.segments if song.segment_span(s)[0] < end and song.segment_span(s)[1] > start]
    if not segments:
        raise ToolError(f"track {track.name} has no segments in those bars")
    if ctx.show is None:
        raise ToolError("showing editors needs the Canovaccio window")
    ctx.show(track, segments, view)
    return {"track": track.name, "view": view, "segments": len(segments)}


# --- accordi: riconoscimento e sigle (2026-12-21) -----------------------------------------------------------


def detect_chords(ctx: Context, args: dict) -> dict:
    """Riconosce gli accordi dalle note delle tracce indicate (o di tutte) in from_bar–to_bar e li scrive nella
    traccia accordi, come la registrazione sulla traccia accordi (core.chord_track.chords_from_notes)."""
    from ..core.chord_track import chords_from_notes

    doc = _doc(ctx)
    song = doc.song
    first, after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    refs = args.get("tracks")
    tracks = [find_track(song, r, notes_only=True) for r in refs] if refs else \
        [t for t in song.tracks if t.kind != CHORDS and not t.instrument.is_percussion and t.channel != DRUM_CHANNEL]
    # le note di tutte le tracce come una sola esecuzione, con le posizioni dall'inizio del tratto
    notes = [Note(p.start - start, p.duration, p.midi) for t in tracks for p in song.placed_notes(t)
             if start <= p.start < end]
    events = chords_from_notes(song, start, notes, end - start)
    if not events:
        raise ToolError("no chords recognised in those notes")
    commands, seg = _chord_segment_commands(song, args, first, after, start, end, events)
    _run(ctx, doc, commands, "Detect chords")
    return {"chords": [{**_where(song, start + e.pos), "chord": e.name} for e in events], "style": seg.style,
            "section": seg.section}


def chord_symbols(ctx: Context, args: dict) -> dict:
    """Sigle d'accordo in partitura su una traccia normale (testi sopra il rigo, diversi dalla traccia accordi).
    Di default sostituiscono quelle che c'erano nel tratto."""
    from ..core.chords import looks_like_symbol
    from ..core.document import SetChords

    doc = _doc(ctx)
    song = doc.song
    track = find_track(song, args.get("track"), notes_only=True)
    _first, _after, start, end = _range(song, args.get("from_bar"), args.get("to_bar"))
    symbols = args.get("chords")
    if not isinstance(symbols, list):
        raise ToolError("chords: a list of {bar, at, chord}")
    points = []
    for i, c in enumerate(symbols):
        what = f"chords[{i}]"
        if not isinstance(c, dict):
            raise ToolError(f"{what}: must be an object with bar, at, chord")
        pos = _absolute(song, c.get("bar"), c.get("at", 0), what)
        if not start <= pos < end:
            raise ToolError(f"{what}: bar {c.get('bar')} is outside from_bar–to_bar")
        text = str(c.get("chord", "")).strip()
        if not looks_like_symbol(text):
            raise ToolError(f"{what}: {text!r} does not look like a chord symbol (C, F#m7, Bbmaj7, D/F#…)")
        points.append((pos, text))
    place = cover(song, track, [(p, p) for p, _t in points], start, end)
    edited: dict[str, list] = {}  # id del gruppo → sigle in lavorazione
    groups: dict[str, Group] = {}
    if args.get("replace", True):  # via le sigle che cadono nel tratto (nei segmenti che c'erano)
        for seg, a, b in place.targets:
            if b <= start or a >= end or seg.id in place.groups:
                continue
            group = song.groups[seg.group_id]
            groups[group.id] = group
            edited[group.id] = [(p, t) for p, t in edited.get(group.id, group.chords)
                                if not start <= a + p - seg.trim < end]
    for pos, text in points:
        seg, group, a, _b = place.at(song, pos)
        groups[group.id] = group
        current = edited.get(group.id, list(group.chords))
        rel = pos - a + seg.trim
        edited[group.id] = sorted([(p, t) for p, t in current if p != rel] + [(rel, text)])
    for group in place.groups.values():  # i gruppi nuovi entrano già con le loro sigle
        group.chords = edited.pop(group.id, [])
    commands: list[Command] = [SetChords(groups[gid], chords) for gid, chords in edited.items()]
    if place.added:
        commands.append(AddSegments(place.added))
    _run(ctx, doc, commands, "Chord symbols")
    return {"track": track.name, "symbols": len(points)}


# --- elenco per tools/list -----------------------------------------------------------------------------------

_BAR = {"type": "integer", "minimum": 1, "description": "Bar number, starting from 1 as in the ruler."}
_AT = {"type": "string", "description": "Offset from the start of the bar in fractions of a whole note: "
                                        "\"0\", \"1/4\" (2nd beat in 4/4), \"3/8\", \"1/12\" for triplets."}
_TRACK = {"type": "string", "description": "Track id, name, or number from 1 (order of the Tracks tab)."}

TOOLS: list[dict] = [
    {"name": "get_song", "handler": get_song,
     "description": "Overview of the song open in Canovaccio: title, tempo, time signature and key (with the bar "
                    "where each change starts), tracks with their segments, the chord track with its chords, styles "
                    "and sections, and where the play position is. Call it first.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "read_notes", "handler": read_notes,
     "description": "Notes of a track in a range of bars, in the same format write_notes takes: bar, at, dur "
                    "(fractions of a whole note), pitch (C4 = middle C), midi, vel.",
     "inputSchema": {"type": "object", "properties": {"track": _TRACK, "from_bar": _BAR, "to_bar": _BAR},
                     "required": ["track"]}},
    {"name": "write_notes", "handler": write_notes,
     "description": "Write notes into bars from_bar–to_bar (to_bar included) of a track. By default replace=true: "
                    "the notes that start in those bars are removed first, so to change a passage read it, edit it "
                    "and write it back. Where the track has no segment one is created. One undo step. Notes in a "
                    "clone (linked copy) change in all its copies. Durations and positions are exact fractions of a "
                    "whole note: 1/4 quarter, 1/8 eighth, 1/12 eighth-note triplet, 3/8 dotted quarter. Drums: "
                    "pitch as GM drum map numbers (36 kick, 38 snare, 42 closed hi-hat, 46 open hi-hat, 49 crash, "
                    "51 ride).",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "from_bar": _BAR, "to_bar": _BAR,
         "replace": {"type": "boolean", "description": "Remove the notes that start in the range first "
                                                       "(default true)."},
         "notes": {"type": "array", "items": {"type": "object", "properties": {
             "bar": _BAR, "at": _AT,
             "dur": {"type": "string", "description": "Duration in fractions of a whole note (\"1/4\")."},
             "pitch": {"type": ["string", "integer"], "description": "Note name with octave (\"C4\", \"F#3\", "
                                                                     "\"Bb2\") or MIDI number."},
             "vel": {"type": "integer", "minimum": 1, "maximum": 127, "description": "Velocity (default: the "
                                                                                     "track's)."},
             "staccato": {"type": "boolean"}, "tie": {"type": "boolean", "description": "Tied to the next note "
                                                                                       "of the same pitch."},
             "voice": {"type": "integer", "enum": [1, 2]},
             "strum": {"type": "string", "enum": ["down", "up"], "description": "Strum of a chord (guitar): "
                                                                             "notes played one after the other."}},
             "required": ["bar", "dur", "pitch"]}},
         "slurs": {"type": "array", "description": "Phrase slurs (legato) between notes written in this call: the "
                                                   "first and last note by bar/at (in a chord the top note; pitch or "
                                                   "voice pick another). Notes under a slur play connected.",
                   "items": {"type": "object", "properties": {
                       "from": {"type": "object", "properties": {"bar": _BAR, "at": _AT,
                                                                 "pitch": {"type": ["string", "integer"]},
                                                                 "voice": {"type": "integer"}}},
                       "to": {"type": "object", "properties": {"bar": _BAR, "at": _AT,
                                                               "pitch": {"type": ["string", "integer"]},
                                                               "voice": {"type": "integer"}}}},
                             "required": ["from", "to"]}}},
         "required": ["track", "from_bar", "to_bar", "notes"]}},
    {"name": "copy_bars", "handler": copy_bars,
     "description": "Copy the notes of bars from_bar–to_bar to dest_bar, one or more times in a row (for "
                    "repeats, verses, choruses). All note tracks, or only those listed. Replaces what is there.",
     "inputSchema": {"type": "object", "properties": {
         "from_bar": _BAR, "to_bar": _BAR, "dest_bar": _BAR,
         "times": {"type": "integer", "minimum": 1, "maximum": 64},
         "tracks": {"type": "array", "items": _TRACK}},
         "required": ["from_bar", "to_bar", "dest_bar"]}},
    {"name": "clear_bars", "handler": clear_bars,
     "description": "Empty bars from_bar–to_bar of a track (also the chord track): segments inside are removed, "
                    "segments that stick out are shortened.",
     "inputSchema": {"type": "object", "properties": {"track": _TRACK, "from_bar": _BAR, "to_bar": _BAR},
                     "required": ["track", "from_bar"]}},
    {"name": "add_track", "handler": add_track,
     "description": "Add a track at the bottom. program: General MIDI 1–128 as numbered in Canovaccio (1 Acoustic "
                    "Grand Piano, 25 Acoustic Guitar nylon, 33 Acoustic Bass, 34 Electric Bass finger, 41 Violin, "
                    "49 String Ensemble 1, 57 Trumpet, 66 Alto Sax, 74 Flute, 89 Pad 1). drums=true for a drum kit "
                    "on channel 10. The channel is the first free one if not given.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "program": {"type": "integer", "minimum": 1, "maximum": 128},
         "drums": {"type": "boolean"}, "channel": {"type": "integer", "minimum": 1, "maximum": 16},
         "clef": {"type": "string", "enum": ["treble", "bass"]}},
         "required": ["name"]}},
    {"name": "set_track", "handler": set_track,
     "description": "Change name, instrument (program 1–128 or drums), MIDI channel or clef of a track.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "name": {"type": "string"},
         "program": {"type": "integer", "minimum": 1, "maximum": 128}, "drums": {"type": "boolean"},
         "channel": {"type": "integer", "minimum": 1, "maximum": 16},
         "clef": {"type": "string", "enum": ["treble", "bass"]}},
         "required": ["track"]}},
    {"name": "set_mute_solo", "handler": set_mute_solo,
     "description": "Mute or solo a track, like its M and S buttons: it acts at once on playback and is not an undo "
                    "step. Solo is exclusive (it turns off the other tracks' solo); solo on the chord track is its "
                    "chord preview.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "mute": {"type": "boolean"}, "solo": {"type": "boolean"}},
         "required": ["track"]}},
    {"name": "delete_track", "handler": delete_track,
     "description": "Delete a track with all its segments.",
     "inputSchema": {"type": "object", "properties": {"track": _TRACK}, "required": ["track"]}},
    {"name": "set_chords", "handler": set_chords,
     "description": "Write the chords of bars from_bar–to_bar in the chord track (created if missing). The range "
                    "becomes one chord segment, replacing what was there: use one call per section (verse, chorus…). "
                    "Each chord: bar, at (offset in the bar, default 0), chord name such as C, Am, F#m7, Bbmaj7, G7, "
                    "Dm7b5, Csus4, C/E, N.C. A chord lasts until the next one. style (path of a style file, default "
                    "the one already used there or the song's first), section (e.g. \"Main A\", see list_styles) and "
                    "fill (e.g. \"Fill In AA\", played in the last bar) are used by generate_style.",
     "inputSchema": {"type": "object", "properties": {
         "from_bar": _BAR, "to_bar": _BAR,
         "chords": {"type": "array", "items": {"type": "object", "properties": {
             "bar": _BAR, "at": _AT, "chord": {"type": "string"}}, "required": ["bar", "chord"]}},
         "style": {"type": "string"}, "section": {"type": "string"}, "fill": {"type": "string"},
         "label": {"type": "string", "description": "Label shown on the segment, e.g. \"Verse\"."}},
         "required": ["from_bar", "to_bar", "chords"]}},
    {"name": "list_styles", "handler": list_styles,
     "description": "Styles of the song (or the style file given in path) with their sections and length in bars.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}},
    {"name": "add_style", "handler": add_style,
     "description": "Add a style file (.sty, .prs, .sst, .fps, .bcs or Canovaccio .stile) to the song's styles.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "generate_style", "handler": generate_style,
     "description": "Generate the accompaniment (drums, bass, chords… in the \"Style · …\" tracks) from the chord "
                    "track segments that have a style and a section: all of them, or those touching "
                    "from_bar–to_bar. Like Track › Generate.",
     "inputSchema": {"type": "object", "properties": {"from_bar": _BAR, "to_bar": _BAR}}},
    {"name": "set_song", "handler": set_song,
     "description": "Set title, tempo (BPM), key (\"C\", \"Am\", \"F#m\", \"Bb\") and time signature (\"4/4\", "
                    "\"3/4\", \"6/8\"). With bar > 1, tempo, key and time signature change from that bar on.",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string"}, "tempo": {"type": "number"}, "key": {"type": "string"},
         "time_signature": {"type": "string"}, "bar": _BAR}}},
    {"name": "set_volume", "handler": set_volume,
     "description": "Volume (0–127, MIDI CC7) of a track from the start of a bar, as the mixer's Write does.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "bar": _BAR, "value": {"type": "integer", "minimum": 0, "maximum": 127}},
         "required": ["track", "value"]}},
    {"name": "play", "handler": play,
     "description": "Start playing, from the given bar or from the play position.",
     "inputSchema": {"type": "object", "properties": {"bar": _BAR}}},
    {"name": "stop", "handler": stop,
     "description": "Stop playing (the play position stays where it stopped).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "go_to_bar", "handler": go_to_bar,
     "description": "Move the play position to the start of a bar.",
     "inputSchema": {"type": "object", "properties": {"bar": _BAR}, "required": ["bar"]}},
    {"name": "undo", "handler": undo,
     "description": "Undo the last change in the song (Edit › Undo).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "redo", "handler": redo,
     "description": "Redo the last undone change (Edit › Redo).",
     "inputSchema": {"type": "object", "properties": {}}},
    # 2026-12-21, seconda serie (richiesta dell'utente)
    {"name": "transpose_notes", "handler": transpose_notes,
     "description": "Transpose the notes that start in bars from_bar–to_bar of a track: by semitones, or by steps "
                    "(degrees of the key's scale, so the notes stay in key).",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "from_bar": _BAR, "to_bar": _BAR, "semitones": {"type": "integer"},
         "steps": {"type": "integer"}}, "required": ["track", "from_bar"]}},
    {"name": "quantize_notes", "handler": quantize_notes,
     "description": "Align notes in bars from_bar–to_bar to a grid: \"1/4\", \"1/8\", \"1/16\", \"1/32\", "
                    "\"1/8 triplet\", \"1/16 triplet\", \"1/4 dotted\", \"1/8 dotted\" or a fraction. mode: start, "
                    "start+length (default) or start+end.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "from_bar": _BAR, "to_bar": _BAR, "grid": {"type": "string"},
         "mode": {"type": "string", "enum": ["start", "start+length", "start+end"]}},
         "required": ["track", "from_bar"]}},
    {"name": "set_velocity", "handler": set_velocity,
     "description": "Velocity of the notes in bars from_bar–to_bar: value for all, or value → end_value for a "
                    "crescendo/diminuendo; humanize (0–40) adds a small random variation so it sounds less "
                    "mechanical (alone, it varies the current velocities).",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "from_bar": _BAR, "to_bar": _BAR,
         "value": {"type": "integer", "minimum": 1, "maximum": 127},
         "end_value": {"type": "integer", "minimum": 1, "maximum": 127},
         "humanize": {"type": "integer", "minimum": 0, "maximum": 40}}, "required": ["track", "from_bar"]}},
    {"name": "set_segment", "handler": set_segment,
     "description": "Change a segment: label, transpose (semitones, applied when it plays), move_to_bar and/or "
                    "to_track. Pick it by segment id (from get_song) or by track and bar.",
     "inputSchema": {"type": "object", "properties": {
         "segment": {"type": "string"}, "track": _TRACK, "bar": _BAR, "label": {"type": "string"},
         "transpose": {"type": "integer"}, "move_to_bar": _BAR, "to_track": _TRACK}}},
    {"name": "duplicate_segment", "handler": duplicate_segment,
     "description": "Repeat a segment from dest_bar (default: right after it), times copies in a row. linked=true "
                    "(default) makes clones that share the notes, so editing one changes all; linked=false makes "
                    "independent copies. Good for building verse/chorus structure.",
     "inputSchema": {"type": "object", "properties": {
         "segment": {"type": "string"}, "track": _TRACK, "bar": _BAR, "dest_bar": _BAR,
         "times": {"type": "integer", "minimum": 1, "maximum": 64}, "linked": {"type": "boolean"}}}},
    {"name": "delete_segment", "handler": delete_segment,
     "description": "Delete a segment, by segment id (from get_song) or by track and bar.",
     "inputSchema": {"type": "object", "properties": {"segment": {"type": "string"}, "track": _TRACK,
                                                      "bar": _BAR}}},
    {"name": "move_track", "handler": move_track,
     "description": "Move a track to another position (from 1) in the Tracks tab.",
     "inputSchema": {"type": "object", "properties": {"track": _TRACK, "position": {"type": "integer",
                                                                                    "minimum": 1}},
                     "required": ["track", "position"]}},
    {"name": "duplicate_track", "handler": duplicate_track,
     "description": "Add an empty track below this one with the same instrument, channel, sounds and clef "
                    "(Track › Duplicate Track).",
     "inputSchema": {"type": "object", "properties": {"track": _TRACK, "name": {"type": "string"}},
                     "required": ["track"]}},
    {"name": "set_controller", "handler": set_controller,
     "description": "Write a MIDI controller on a track: pan (0 left, 64 centre, 127 right), reverb, chorus, "
                    "modulation, expression, sustain (0 up, 127 down), legato (68) or a number 0–127. One point at "
                    "bar/at, or with to_bar (and to_at, end_value) a ramp from value to end_value, one step apart "
                    "(default 1/32), shape linear, exp (slow then fast: swells, crescendos) or log (fast then slow); "
                    "a ramp replaces that controller's points in its range. For the volume use set_volume.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "controller": {"type": ["string", "integer"]}, "bar": _BAR, "at": _AT,
         "value": {"type": "integer", "minimum": 0, "maximum": 127}, "to_bar": _BAR, "to_at": _AT,
         "end_value": {"type": "integer", "minimum": 0, "maximum": 127}, "step": {"type": "string"},
         "shape": {"type": "string", "enum": ["linear", "exp", "log"]}},
         "required": ["track", "controller", "value"]}},
    {"name": "set_pitch_bend", "handler": set_pitch_bend,
     "description": "Pitch bend on a track, for scoops, falls and blues bends. value in semitones (unit "
                    "\"semitones\", default; range is the synth's bend range, default 2) or raw -8192…8191 (unit "
                    "\"raw\"). Give single points and/or a ramp {from: {bar, at, value}, to: {bar, at, value}, step "
                    "(default 1/64), shape}: a ramp replaces the bends in its range. reset: true puts the wheel back to "
                    "0 1/64 after the last point, or reset: {bar, at} at that point. Example scoop: ramp from -1 at "
                    "the note start to 0 an 1/16 later.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "unit": {"type": "string", "enum": ["semitones", "raw"]}, "range": {"type": "number"},
         "points": {"type": "array", "items": {"type": "object", "properties": {
             "bar": _BAR, "at": _AT, "value": {"type": "number"}}, "required": ["bar", "value"]}},
         "ramp": {"type": "object", "properties": {
             "from": {"type": "object", "properties": {"bar": _BAR, "at": _AT, "value": {"type": "number"}}},
             "to": {"type": "object", "properties": {"bar": _BAR, "at": _AT, "value": {"type": "number"}}},
             "step": {"type": "string"}, "shape": {"type": "string", "enum": ["linear", "exp", "log"]}}},
         "reset": {"type": ["boolean", "object"]}}, "required": ["track"]}},
    {"name": "vibrato", "handler": vibrato,
     "description": "Vibrato from bar/at to to_bar/to_at: a pitch-bend wave of depth semitones (default 0.3) at rate "
                    "oscillations per second (default 5.5), growing over the first part (delay, default 0.3 of the "
                    "length), ending with the wheel at 0; it replaces the bends there. mode \"modulation\" writes a "
                    "CC1 rise to depth (0–127) instead, for SoundFonts with their own vibrato.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "bar": _BAR, "at": _AT, "to_bar": _BAR, "to_at": _AT, "depth": {"type": "number"},
         "rate": {"type": "number"}, "delay": {"type": "number"}, "range": {"type": "number"},
         "mode": {"type": "string", "enum": ["bend", "modulation"]}}, "required": ["track", "bar", "to_bar"]}},
    {"name": "fade", "handler": fade,
     "description": "Fade in or out over bars from_bar–to_bar with Expression (CC11) steps (default every 1/8): "
                    "direction in (0→127) or out (127→0), or start_value/end_value. It replaces the CC11 already "
                    "there.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "from_bar": _BAR, "to_bar": _BAR, "direction": {"type": "string", "enum": ["in", "out"]},
         "start_value": {"type": "integer", "minimum": 0, "maximum": 127},
         "end_value": {"type": "integer", "minimum": 0, "maximum": 127}, "step": {"type": "string"},
         "shape": {"type": "string", "enum": ["linear", "exp", "log"]}},
         "required": ["track", "from_bar", "to_bar"]}},
    {"name": "read_events", "handler": read_events,
     "description": "Controllers (volume, pan, sustain…), pitch bend and aftertouch of a track in a range of bars.",
     "inputSchema": {"type": "object", "properties": {"track": _TRACK, "from_bar": _BAR, "to_bar": _BAR},
                     "required": ["track"]}},
    {"name": "play_loop", "handler": play_loop,
     "description": "Play bars from_bar–to_bar over and over, until stop (or play without loop).",
     "inputSchema": {"type": "object", "properties": {"from_bar": _BAR, "to_bar": _BAR},
                     "required": ["from_bar", "to_bar"]}},
    {"name": "show", "handler": show,
     "description": "Open the score (default) or the grid (piano roll) of a track on bars from_bar–to_bar in "
                    "Canovaccio, so the user sees what was written.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "from_bar": _BAR, "to_bar": _BAR, "view": {"type": "string", "enum": ["score", "grid"]}},
         "required": ["track", "from_bar"]}},
    {"name": "detect_chords", "handler": detect_chords,
     "description": "Recognise the chords played in bars from_bar–to_bar (all note tracks except drums, or the "
                    "tracks listed) and write them in the chord track as one segment, like set_chords (style, "
                    "section, fill, label work the same).",
     "inputSchema": {"type": "object", "properties": {
         "from_bar": _BAR, "to_bar": _BAR, "tracks": {"type": "array", "items": _TRACK}, "style": {"type": "string"},
         "section": {"type": "string"}, "fill": {"type": "string"}, "label": {"type": "string"}},
         "required": ["from_bar", "to_bar"]}},
    {"name": "chord_symbols", "handler": chord_symbols,
     "description": "Chord symbols printed above the staff of a normal track (text only, they do not play and are "
                    "not the chord track). By default they replace the symbols already in from_bar–to_bar.",
     "inputSchema": {"type": "object", "properties": {
         "track": _TRACK, "from_bar": _BAR, "to_bar": _BAR, "replace": {"type": "boolean"},
         "chords": {"type": "array", "items": {"type": "object", "properties": {
             "bar": _BAR, "at": _AT, "chord": {"type": "string"}}, "required": ["bar", "chord"]}}},
         "required": ["track", "from_bar", "chords"]}},
]

_BY_NAME = {t["name"]: t for t in TOOLS}


def tool_list() -> list[dict]:
    """Gli strumenti per tools/list (senza il riferimento alla funzione)."""
    return [{k: v for k, v in t.items() if k != "handler"} for t in TOOLS]


def call_tool(ctx: Context, name: str, args: dict | None) -> tuple[str, bool]:
    """Esegue uno strumento: (testo JSON del risultato o messaggio d'errore, è un errore)."""
    tool = _BY_NAME.get(name)
    if tool is None:
        return f"unknown tool {name!r}", True
    try:
        result = tool["handler"](ctx, dict(args or {}))
    except ToolError as exc:
        return str(exc), True
    return json.dumps(result, ensure_ascii=False), False
