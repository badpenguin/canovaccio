"""Controller Editor, parte senza GTK (core.controllers, 2026-12-21)."""

from fractions import Fraction

from editor.core.controllers import (FIXED, Lane, add_point, delete_points, lane_points, lanes_for, move_point,
                                     segment_for, value_text)
from editor.core.document import Document
from editor.core.model import BEND, CC, ControlEvent, Group, Segment, Song, Track


def _song():
    """Una traccia con due segmenti di due misure (4/4); il secondo è un clone del primo."""
    song = Song()
    track = Track("Sax")
    song.tracks.append(track)
    group = Group("Sax", 2, events=[ControlEvent(Fraction(0), CC, 11, 90), ControlEvent(Fraction(1, 2), BEND, 0, 100)])
    song.groups[group.id] = group
    first = Segment(group.id, 0, Fraction(2))
    clone = Segment(group.id, 4, Fraction(2), clone_of=first.id)
    track.segments += [first, clone]
    return song, track, first, clone


def test_lanes_fixed_and_present():
    song, _track, first, _clone = _song()
    names = [lane.name for lane in lanes_for(song, [first])]
    assert names[:5] == ["Volume", "Pan", "Modulation", "Pitch Bend", "Aftertouch"]
    assert names[5:] == ["Expression (11)"]  # c'è nel segmento: compare dopo i fissi


def test_points_in_segments_and_clones():
    song, _track, first, clone = _song()
    bend = next(lane for lane in FIXED if lane.kind == BEND)
    points = lane_points(song, [first, clone], bend)
    assert [p.pos for p in points] == [Fraction(1, 2), Fraction(4) + Fraction(1, 2)]  # anche nel clone
    assert segment_for(song, [first, clone], Fraction(1)) is first
    assert segment_for(song, [first, clone], Fraction(9, 2)) is None  # il clone non si modifica


def test_add_move_delete_with_undo():
    song, track, first, _clone = _song()
    doc = Document(song)
    expr = Lane("Expression", CC, 11)
    doc.execute(add_point(song, first, expr, Fraction(1), 40))
    assert [(p.pos, p.event.value) for p in lane_points(song, [first], expr)] == [(0, 90), (1, 40)]
    doc.execute(add_point(song, first, expr, Fraction(1), 200))  # stesso istante: sostituito, valore limitato
    assert [p.event.value for p in lane_points(song, [first], expr)] == [90, 127]
    point = lane_points(song, [first], expr)[1]
    doc.execute(move_point(song, point, expr, Fraction(5), 10))  # oltre la fine: resta nel segmento
    moved = lane_points(song, [first], expr)[1]
    assert moved.pos < 2 and moved.event.value == 10
    assert move_point(song, moved, expr, moved.pos, 10) is None  # niente da cambiare
    doc.execute(delete_points(lane_points(song, [first], expr)))
    assert lane_points(song, [first], expr) == []
    doc.undo()
    assert len(lane_points(song, [first], expr)) == 2
    assert track.segments  # (la traccia resta com'era)


def test_value_text():
    bend = Lane("Pitch Bend", BEND)
    assert value_text(bend, 4096) == "+4096 (+1.00 st)"
    pan = Lane("Pan", CC, 10)
    assert [value_text(pan, v) for v in (0, 64, 127)] == ["L64", "C", "R63"]
    assert bend.clamp(9000) == 8191 and bend.low == -8192
