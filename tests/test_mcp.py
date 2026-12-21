"""Server MCP (2026-12-21): strumenti sul brano aperto, messaggi JSON-RPC, controlli di sicurezza, una prova HTTP vera."""

import json
import threading
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path

import pytest

from editor.core.chord_track import CANCEL
from editor.mcp import protocol
from editor.mcp.server import McpServer, check_request
from editor.mcp.tools import Context, ToolError, call_tool, parse_chord, parse_pitch
from editor.session import Session

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture
def session():
    """Brano nuovo (File > New: "Track 1" con un segmento di una misura), audio muto."""
    s = Session(backend="null")
    s.new_document()
    yield s
    s.close()


def _ctx(s: Session, messages: list | None = None) -> Context:
    return Context(document=lambda: s.document, transport=s.transport,
                   message=(messages.append if messages is not None else (lambda _t: None)))


def call(s: Session, tool: str, **args):
    """Chiama uno strumento; ToolError se il risultato è un errore, altrimenti il JSON decodificato."""
    text, is_error = call_tool(_ctx(s), tool, args)
    if is_error:
        raise ToolError(text)
    return json.loads(text)


def test_parse_pitch_and_chord():
    assert parse_pitch("C4") == (60, parse_pitch("C4")[1]) and parse_pitch("C4")[0] == 60
    assert parse_pitch("F#3")[0] == 54 and parse_pitch("Bb2")[0] == 46 and parse_pitch(38) == (38, None)
    assert parse_pitch("B#3")[0] == 60  # Si# della terza ottava = Do centrale
    with pytest.raises(ToolError):
        parse_pitch("H4")
    assert parse_chord("Am7") == ("A", 10, "")
    assert parse_chord("F#m7b5") == ("F#", 11, "")
    assert parse_chord("Bbmaj7") == ("Bb", 2, "")
    assert parse_chord("C/E") == ("C", 0, "E")
    assert parse_chord("C6/9") == ("C", 6, "")  # "6/9" non è un basso
    assert parse_chord("N.C.")[1] == CANCEL
    with pytest.raises(ToolError):
        parse_chord("Cxyz")


def test_write_notes_creates_segments_and_is_one_undo_step(session):
    doc = session.document
    track = doc.song.tracks[0]
    result = call(session, "write_notes", track="Track 1", from_bar=1, to_bar=4, notes=[
        {"bar": 1, "at": "0", "dur": "1/4", "pitch": "C4"},
        {"bar": 3, "at": "1/4", "dur": "1/2", "pitch": "E4", "vel": 90},
        {"bar": 4, "at": "1/12", "dur": "1/12", "pitch": 67},
    ])
    assert result["written"] == 3
    placed = [(p.start, p.midi, p.note.velocity) for p in doc.song.placed_notes(track)]
    assert placed == [(0, 60, 100), (Fraction(9, 4), 64, 90), (Fraction(37, 12), 67, 100)]
    assert len(track.segments) == 2  # quello di File > New (misura 1) e uno nuovo per le misure 3–4
    assert doc.song.segment_span(track.segments[1]) == (2, 4)
    doc.undo()
    assert list(doc.song.placed_notes(track)) == [] and len(track.segments) == 1


def test_write_notes_replaces_and_read_notes_round_trip(session):
    call(session, "write_notes", track="1", from_bar=1, to_bar=1,
         notes=[{"bar": 1, "at": "0", "dur": "1/4", "pitch": "C4"}, {"bar": 1, "at": "1/2", "dur": "1/4", "pitch": "D4"}])
    call(session, "write_notes", track="1", from_bar=1, to_bar=1,
         notes=[{"bar": 1, "at": "1/4", "dur": "1/8", "pitch": "G4", "staccato": True}])
    notes = call(session, "read_notes", track="1", from_bar=1, to_bar=1)["notes"]
    assert notes == [{"bar": 1, "at": "1/4", "dur": "1/8", "pitch": "G4", "midi": 67, "vel": 100, "staccato": True}]
    call(session, "write_notes", track="1", from_bar=1, to_bar=1, replace=False,
         notes=[{"bar": 1, "at": "0", "dur": "1/4", "pitch": "C4"}])
    assert len(call(session, "read_notes", track="1", from_bar=1)["notes"]) == 2


def test_write_notes_errors(session):
    with pytest.raises(ToolError, match="outside"):
        call(session, "write_notes", track="1", from_bar=1, to_bar=1, notes=[{"bar": 2, "dur": "1/4", "pitch": "C4"}])
    with pytest.raises(ToolError, match="past the end"):
        call(session, "write_notes", track="1", from_bar=1, to_bar=1, notes=[{"bar": 1, "at": "1", "dur": "1/4",
                                                                              "pitch": "C4"}])
    with pytest.raises(ToolError, match="not found"):
        call(session, "write_notes", track="Nope", from_bar=1, to_bar=1, notes=[])
    session.close_document()
    with pytest.raises(ToolError, match="No song is open"):
        call(session, "get_song")


def test_tracks_song_and_volume(session):
    added = call(session, "add_track", name="Bass", program=34)
    assert added["channel"] == 2 and added["instrument"] == "034 Electric Bass (finger)"
    drums = call(session, "add_track", name="Drums", drums=True)
    assert drums["channel"] == 10
    song = session.document.song
    assert song.tracks[1].clef.name == "bass"
    call(session, "set_track", track="Bass", name="Fretless", program=36)
    assert song.tracks[1].name == "Fretless" and song.tracks[1].instrument.program == 35
    call(session, "set_song", title="Test", tempo=96, key="Am", time_signature="3/4")
    assert (song.title, song.tempos.initial, str(song.keys.initial), str(song.meters.initial)) == \
        ("Test", 96.0, "Am", "3/4")
    call(session, "set_song", tempo=120, bar=5)
    assert song.tempos.at(song.meters.bar_start(4)) == 120 and song.tempos.initial == 96
    call(session, "set_volume", track="Track 1", bar=1, value=80)
    assert any(e.number == 7 and e.value == 80 for _p, e in song.placed_events(song.tracks[0]))
    call(session, "delete_track", track="Drums")
    assert [t.name for t in song.tracks] == ["Track 1", "Fretless"]
    overview = call(session, "get_song")
    assert overview["title"] == "Test" and [t["name"] for t in overview["tracks"]] == ["Track 1", "Fretless"]


def test_mute_and_solo(session):
    """set_mute_solo (2026-12-21): Mute e Solo come i pulsanti, fuori da Ctrl+Z; Solo esclusivo; il play li segue."""
    call(session, "add_track", name="Bass", program=34)
    song = session.document.song
    steps = len(session.document._undo)
    assert call(session, "set_mute_solo", track="Bass", mute=True) == {"track": "Bass", "mute": True, "solo": False}
    assert song.tracks[1].id in session.transport.silenced  # il play lo segue subito
    assert len(session.document._undo) == steps and session.document.modified  # niente Ctrl+Z, ma da salvare
    call(session, "set_mute_solo", track="Track 1", solo=True)
    call(session, "set_mute_solo", track="Bass", solo=True)  # esclusivo: spegne quello di Track 1
    assert [t.solo for t in song.tracks] == [False, True]
    with pytest.raises(ToolError, match="nothing to change"):
        call(session, "set_mute_solo", track="Bass")


def test_copy_and_clear_bars(session):
    call(session, "write_notes", track="1", from_bar=1, to_bar=2,
         notes=[{"bar": 1, "dur": "1/4", "pitch": "C4"}, {"bar": 2, "at": "1/2", "dur": "1/4", "pitch": "D4"}])
    result = call(session, "copy_bars", from_bar=1, to_bar=2, dest_bar=3, times=2)
    assert result["times"] == 2
    track = session.document.song.tracks[0]
    starts = [(p.start, p.midi) for p in session.document.song.placed_notes(track)]
    assert starts == [(0, 60), (Fraction(3, 2), 62), (2, 60), (Fraction(7, 2), 62), (4, 60), (Fraction(11, 2), 62)]
    session.document.undo()  # un passo solo per tutte le copie
    assert len(list(session.document.song.placed_notes(track))) == 2
    call(session, "clear_bars", track="1", from_bar=2, to_bar=2)
    assert [p.midi for p in session.document.song.placed_notes(track)] == [60]
    with pytest.raises(ToolError, match="overlap"):
        call(session, "copy_bars", from_bar=1, to_bar=2, dest_bar=2)


def test_chords_and_style_generation(session):
    style = str(EXAMPLES / "demo.sty")
    call(session, "set_chords", from_bar=1, to_bar=4, style=style, section="Main A", label="Verse",
         chords=[{"bar": 1, "chord": "C"}, {"bar": 2, "chord": "Am"}, {"bar": 3, "chord": "F"},
                 {"bar": 4, "chord": "G7"}])
    song = session.document.song
    chords = song.chord_track
    assert chords is not None and song.tracks[0] is chords and chords.styles == [str(Path(style).resolve())]
    overview = call(session, "get_song")
    assert [c["chord"] for c in overview["tracks"][0]["chords"]] == ["C", "Am", "F", "G7"]
    # un secondo tratto che si sovrappone: il primo segmento si accorcia
    call(session, "set_chords", from_bar=3, to_bar=4, section="Main B", chords=[{"bar": 3, "chord": "Dm"}])
    assert [song.segment_span(s) for s in chords.segments] == [(0, 2), (2, 4)]
    assert chords.segments[1].style == chords.styles[0]  # lo stile del tratto che c'era
    sections = call(session, "list_styles")["styles"][0]["sections"]
    assert {"name": "Main A", "bars": 2} in sections
    result = call(session, "generate_style")
    assert result["generated"] == 2 and not result["warnings"]
    assert any(t.kind == "style" for t in song.tracks)


def test_play_stop_go_to_bar_and_undo(session):
    call(session, "write_notes", track="1", from_bar=1, to_bar=8, notes=[{"bar": 8, "dur": "1/4", "pitch": "C4"}])
    assert call(session, "go_to_bar", bar=3)["bar"] == 3
    assert call(session, "play")["state"] == "playing"
    assert call(session, "stop")["state"] == "paused"
    assert call(session, "undo")["undone"] == "MCP: Write notes"
    assert call(session, "redo")["redone"] == "MCP: Write notes"


def test_protocol_messages(session):
    ctx = _ctx(session)
    init = protocol.handle(ctx, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["protocolVersion"] == "2025-06-18" and "tools" in init["result"]["capabilities"]
    newer = protocol.handle(ctx, {"jsonrpc": "2.0", "id": 2, "method": "initialize",
                                  "params": {"protocolVersion": "2099-01-01"}})
    assert newer["result"]["protocolVersion"] == protocol.PROTOCOL_VERSIONS[0]
    assert protocol.handle(ctx, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = [t["name"] for t in protocol.handle(ctx, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
             ["result"]["tools"]]
    assert {"get_song", "write_notes", "set_chords", "generate_style", "play", "stop", "go_to_bar"} <= set(names)
    bad = protocol.handle(ctx, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                "params": {"name": "write_notes", "arguments": {"track": "x"}}})
    assert bad["result"]["isError"] is True
    assert protocol.handle(ctx, {"jsonrpc": "2.0", "id": 5, "method": "nope"})["error"]["code"] == -32601
    assert json.loads(protocol.handle_body(ctx, b"{oops"))["error"]["code"] == -32700


def test_security_checks():
    ok = ("POST", None, "127.0.0.1:47113", "application/json", 47113)
    assert check_request(*ok) is None
    assert check_request("POST", None, "localhost:47113", "application/json; charset=utf-8", 47113) is None
    assert check_request("POST", "https://evil.example", "127.0.0.1:47113", "application/json", 47113)[0] == 403
    assert check_request("POST", "null", "127.0.0.1:47113", "application/json", 47113)[0] == 403
    assert check_request("POST", None, "evil.example:47113", "application/json", 47113)[0] == 403  # DNS rebinding
    assert check_request("POST", None, "127.0.0.1:47113", "text/plain", 47113)[0] == 415
    assert check_request("GET", None, "127.0.0.1:47113", None, 47113)[0] == 405


def test_http_server_end_to_end(session):
    """Il server vero su una porta libera: initialize, una nota scritta, una richiesta "dal browser" rifiutata."""
    from gi.repository import GLib

    server = McpServer(_ctx(session), port=0)
    server.start()
    results = {}

    def post(body: dict, extra: dict | None = None) -> tuple[int, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        headers.update(extra or {})
        request = urllib.request.Request(server.url, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                results.setdefault("session", reply.headers.get("Mcp-Session-Id"))
                return reply.status, reply.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def client() -> None:
        try:
            results["init"] = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            sid = {"Mcp-Session-Id": results["session"] or ""}
            results["call"] = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "write_notes", "arguments": {"track": "1", "from_bar": 1, "to_bar": 1,
                                                     "notes": [{"bar": 1, "dur": "1/2", "pitch": "A4"}]}}}, sid)
            results["web"] = post({"jsonrpc": "2.0", "id": 3, "method": "ping"}, {"Origin": "https://evil.example"})
            # 2026-12-21: un id di sessione che il server non ha dato (di prima di un riavvio) → 404
            results["old"] = post({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, {"Mcp-Session-Id": "old"})
        finally:
            loop.quit()

    loop = GLib.MainLoop()
    threading.Thread(target=client, daemon=True).start()
    GLib.timeout_add_seconds(10, loop.quit)
    loop.run()
    server.stop()
    assert results["init"][0] == 200 and json.loads(results["init"][1])["result"]["serverInfo"]["name"] == "canovaccio"
    assert results["call"][0] == 200 and json.loads(results["call"][1])["result"]["isError"] is False
    assert results["web"][0] == 403
    assert results["session"] and results["old"][0] == 404
    assert [p.midi for p in session.document.song.placed_notes(session.document.song.tracks[0])] == [69]


# --- seconda serie di strumenti (2026-12-21) ---------------------------------------------------------------


def _notes(s, track="Track 1", from_bar=1, to_bar=None):
    """Note lette con read_notes, come [(misura, at, pitch MIDI, dur, vel)]."""
    out = call(s, "read_notes", track=track, from_bar=from_bar, to_bar=to_bar or from_bar)
    return [(n["bar"], n["at"], n["midi"], n["dur"], n["vel"]) for n in out["notes"]]


def test_transpose_quantize_velocity(session):
    """transpose_notes (semitoni e gradi), quantize_notes, set_velocity (fisso, crescendo, humanize)."""
    call(session, "write_notes", track="Track 1", from_bar=1,
         notes=[{"bar": 1, "at": "0", "pitch": "C4", "dur": "1/4"},
                {"bar": 1, "at": "9/32", "pitch": "E4", "dur": "7/32"},  # un po' in ritardo
                {"bar": 1, "at": "1/2", "pitch": "G4", "dur": "1/4"}])
    call(session, "transpose_notes", track="Track 1", from_bar=1, semitones=2)
    assert [m for _b, _a, m, _d, _v in _notes(session)] == [62, 66, 69]
    call(session, "transpose_notes", track="Track 1", from_bar=1, steps=-1)  # Do maggiore: Re→Do, Fa#→Mi#… resta fuori scala
    assert [m for _b, _a, m, _d, _v in _notes(session)][0] == 60
    call(session, "quantize_notes", track="Track 1", from_bar=1, grid="1/8")
    assert [a for _b, a, _m, _d, _v in _notes(session)] == ["0", "1/4", "1/2"]
    call(session, "set_velocity", track="Track 1", from_bar=1, value=40, end_value=100)
    vels = [v for *_x, v in _notes(session)]
    assert vels[0] == 40 and vels[0] < vels[1] < vels[2]
    call(session, "set_velocity", track="Track 1", from_bar=1, humanize=10)
    assert all(1 <= v <= 127 for *_x, v in _notes(session))
    with pytest.raises(ToolError, match="either semitones or steps"):
        call(session, "transpose_notes", track="Track 1", from_bar=1)
    # un solo passo di Ctrl+Z per comando
    call(session, "undo")
    assert [v for *_x, v in _notes(session)] == vels


def test_strum_round_trip(session):
    call(session, "write_notes", track="Track 1", from_bar=1,
         notes=[{"bar": 1, "pitch": p, "dur": "1/2", "strum": "down"} for p in ("E3", "B3", "E4")])
    out = call(session, "read_notes", track="Track 1", from_bar=1)
    assert {n.get("strum") for n in out["notes"]} == {"down"}
    with pytest.raises(ToolError, match="strum"):
        call(session, "write_notes", track="Track 1", from_bar=1, notes=[{"bar": 1, "pitch": "C4", "strum": "x"}])


def test_segments_and_tracks(session):
    """set_segment, duplicate_segment (clone e copia), delete_segment, move_track, duplicate_track."""
    song = session.document.song
    call(session, "write_notes", track="Track 1", from_bar=1, notes=[{"bar": 1, "pitch": "C4", "dur": "1/4"}])
    seg = song.tracks[0].segments[0]
    call(session, "set_segment", track="Track 1", bar=1, label="Verse", transpose=12)
    assert seg.label == "Verse" and seg.transpose == 12
    out = call(session, "duplicate_segment", segment=seg.id, times=3)
    assert len(out["copies"]) == 3 and len(song.tracks[0].segments) == 4
    assert all(s.group_id == seg.group_id for s in song.tracks[0].segments)  # cloni: stesse note
    call(session, "duplicate_segment", track="Track 1", bar=1, dest_bar=9, linked=False)
    assert song.tracks[0].segments[-1].group_id != seg.group_id
    with pytest.raises(ToolError, match="not enough room"):
        call(session, "duplicate_segment", segment=seg.id, dest_bar=2)
    call(session, "set_segment", segment=seg.id, move_to_bar=6)
    assert seg.start_bar == 5
    call(session, "delete_segment", track="Track 1", bar=9)
    assert len(song.tracks[0].segments) == 4
    dup = call(session, "duplicate_track", track="Track 1")
    assert dup["name"] == "Track 1 (2)" and song.tracks[1].channel == song.tracks[0].channel
    call(session, "move_track", track="Track 1 (2)", position=1)
    assert [t.name for t in song.tracks] == ["Track 1 (2)", "Track 1"]


def test_controllers_fade_events(session):
    """set_controller e fade scrivono CC (creando il segmento se manca); read_events li rilegge."""
    call(session, "add_track", name="Pad", program=89)
    call(session, "set_controller", track="Pad", controller="pan", bar=1, value=20)
    call(session, "set_controller", track="Pad", controller="pan", bar=1, value=30)  # stesso punto: sostituito
    call(session, "fade", track="Pad", from_bar=2, to_bar=3, direction="out")
    events = call(session, "read_events", track="Pad")["events"]
    pans = [e for e in events if e.get("name") == "pan"]
    assert [e["value"] for e in pans] == [30]
    expr = [e["value"] for e in events if e.get("controller") == 11]
    assert expr[0] == 127 and expr[-1] == 0 and expr == sorted(expr, reverse=True) and len(expr) == 16
    call(session, "fade", track="Pad", from_bar=2, to_bar=3, direction="in")  # rifatto: sostituisce
    expr = [e["value"] for e in call(session, "read_events", track="Pad")["events"] if e.get("controller") == 11]
    assert expr[0] == 0 and expr[-1] == 127 and len(expr) == 16
    with pytest.raises(ToolError, match="controller"):
        call(session, "set_controller", track="Pad", controller="nope", value=1)


def test_detect_chords_and_symbols(session):
    """detect_chords dalle note di una traccia; chord_symbols sopra il rigo."""
    song = session.document.song
    call(session, "write_notes", track="Track 1", from_bar=1, to_bar=2,
         notes=[{"bar": 1, "pitch": p, "dur": "1"} for p in ("A3", "C4", "E4")]
         + [{"bar": 2, "pitch": p, "dur": "1"} for p in ("F3", "A3", "C4")])
    out = call(session, "detect_chords", from_bar=1, to_bar=2)
    assert [c["chord"] for c in out["chords"]] == ["Am", "F"]
    assert song.chord_track is not None
    call(session, "chord_symbols", track="Track 1", from_bar=1, to_bar=2,
         chords=[{"bar": 1, "chord": "Am"}, {"bar": 2, "chord": "F"}])
    # File > New ha un segmento di una misura: la sigla di misura 2 va nel segmento creato da write_notes
    texts = [t for seg in song.tracks[1].segments for _p, t in song.groups[seg.group_id].chords]
    assert texts == ["Am", "F"]
    with pytest.raises(ToolError, match="chord symbol"):
        call(session, "chord_symbols", track="Track 1", from_bar=1, chords=[{"bar": 1, "chord": "hello"}])


def test_play_loop(session):
    call(session, "write_notes", track="Track 1", from_bar=1, to_bar=4, notes=[{"bar": 4, "pitch": "C4"}])
    out = call(session, "play_loop", from_bar=2, to_bar=3)
    assert out["loop"] == "2–3" and session.transport.loop is not None
    call(session, "stop")
    with pytest.raises(ToolError, match="window"):
        call(session, "show", track="Track 1", from_bar=1)


def test_expression(session):
    """Rampe dei controller, pitch bend (punti, rampa, reset), vibrato (2026-12-21, prova sul sax)."""
    call(session, "add_track", name="Sax", program=66)
    out = call(session, "set_controller", track="Sax", controller="expression", bar=1, value=40, to_bar=2,
               end_value=120, shape="exp")
    assert out["points"] == 33  # 32 passi da 1/32 più il punto finale
    expr = [e["value"] for e in call(session, "read_events", track="Sax")["events"] if e.get("controller") == 11]
    assert expr[0] == 40 and expr[-1] == 120 and expr == sorted(expr)
    assert expr[16] < (40 + 120) / 2  # exp: a metà è ancora sotto la metà
    # scoop: da -1 semitono a 0 in 1/16, poi un punto singolo e la ruota a 0
    call(session, "set_pitch_bend", track="Sax", ramp={"from": {"bar": 1, "value": -1},
                                                       "to": {"bar": 1, "at": "1/16", "value": 0}},
         points=[{"bar": 1, "at": "1/2", "value": 2}], reset=True)
    bends = [(e["at"], e["value"]) for e in call(session, "read_events", track="Sax")["events"] if e["type"] == "bend"]
    assert bends[0] == ("0", -4096) and ("1/16", 0) in bends and ("1/2", 8191) in bends and bends[-1] == ("33/64", 0)
    with pytest.raises(ToolError, match="bend range"):
        call(session, "set_pitch_bend", track="Sax", points=[{"bar": 1, "value": 3}])
    call(session, "vibrato", track="Sax", bar=2, to_bar=3)
    bends = [e for e in call(session, "read_events", track="Sax", from_bar=2, to_bar=2)["events"] if e["type"] == "bend"]
    values = [e["value"] for e in bends]
    assert len(values) > 20 and min(values) < 0 < max(values) and max(abs(v) for v in values) <= 0.3 / 2 * 8192 + 1
    last = call(session, "read_events", track="Sax", from_bar=3, to_bar=3)["events"]
    assert [(e["at"], e["value"]) for e in last if e["type"] == "bend"] == [("0", 0)]  # ruota a 0 alla fine


def test_solo_off_leaves_mute_alone(session):
    """Accendere e spegnere il Solo su più tracce non mette in Mute nessuna (segnalato dalla prova del 2026-12-21)."""
    call(session, "add_track", name="Bass", program=34)
    call(session, "add_track", name="Sax", program=66)
    call(session, "set_mute_solo", track="Bass", solo=True)
    call(session, "set_mute_solo", track="Sax", solo=True)
    call(session, "set_mute_solo", track="Sax", solo=False)
    assert [(t.mute, t.solo) for t in session.document.song.tracks] == [(False, False)] * 3
    assert not session.transport.silenced


def test_play_position_is_readable(session):
    call(session, "write_notes", track="Track 1", from_bar=1, to_bar=4, notes=[{"bar": 4, "pitch": "C4"}])
    out = call(session, "play", bar=2)
    assert out["bar"] == 2 and len(out["at"]) <= 5  # "0" o frazioni brevi, mai "13/149252"
    call(session, "stop")


def test_slurs(session):
    """Slur in write_notes e read_notes (2026-12-21): fra note della stessa chiamata, tolti con le note sostituite."""
    song = session.document.song
    phrase = [{"bar": 1, "at": at, "pitch": p, "dur": "1/4"} for at, p in (("0", "E4"), ("1/4", "F#4"),
                                                                             ("1/2", "G4"), ("3/4", "A4"))]
    out = call(session, "write_notes", track="Track 1", from_bar=1, notes=phrase,
               slurs=[{"from": {"bar": 1}, "to": {"bar": 1, "at": "1/2"}}])
    assert out["slurs"] == 1
    read = call(session, "read_notes", track="Track 1", from_bar=1)
    assert read["slurs"] == [{"from": {"bar": 1, "at": "0", "pitch": "E4"},
                              "to": {"bar": 1, "at": "1/2", "pitch": "G4"}}]
    call(session, "undo")  # note e slur in un passo solo
    assert not any(song.groups[s.group_id].slurs for s in song.tracks[0].segments)
    call(session, "redo")
    # riscrivere le note toglie i loro slur
    call(session, "write_notes", track="Track 1", from_bar=1, notes=phrase)
    assert call(session, "read_notes", track="Track 1", from_bar=1)["slurs"] == []
    with pytest.raises(ToolError, match="no note written"):
        call(session, "write_notes", track="Track 1", from_bar=1, notes=phrase,
             slurs=[{"from": {"bar": 1, "at": "1/8"}, "to": {"bar": 1, "at": "1/2"}}])


def test_sessions():
    """Mcp-Session-Id (2026-12-21): initialize riconosciuto anche in un batch; id sconosciuto → 404, nessun id → ok."""
    from editor.mcp.server import check_session, is_initialize

    assert is_initialize(b'{"jsonrpc": "2.0", "id": 1, "method": "initialize"}')
    assert is_initialize(b'[{"jsonrpc": "2.0", "id": 1, "method": "initialize"}]')
    assert not is_initialize(b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}') and not is_initialize(b"x")
    assert check_session({"a"}, "a") is None and check_session({"a"}, None) is None
    assert check_session({"a"}, "b")[0] == 404
