"""Controller Editor: un controllo alla volta (scelto dalla tendina in alto) dei segmenti selezionati di una traccia.

2026-12-21, richiesta dell'utente (scelte in core/controllers.py). Il tempo va in orizzontale, con il righello e lo
Snap come nella griglia; il valore in verticale (0–127, il pitch bend da -8192 a 8191 con lo zero a metà). Fra due
punti il valore resta quello del primo: la linea è a gradini, come suona il MIDI.

Mouse: click in uno spazio vuoto dentro un segmento = nuovo punto (agganciato allo Snap, valore all'altezza del
click); trascinare un punto = spostarlo nel tempo e nel valore; click su un punto = selezionarlo; tasto Canc o tasto
destro su un punto = cancellarlo (con lo strumento Delete della toolbar basta il click). Le note della traccia sono
segni chiari sullo sfondo, solo per riferimento. I punti dei cloni sono grigi e non si modificano.
Rotella: avanti/indietro · Ctrl+rotella: zoom · click sul righello: sposta il punto di play.
"""

from __future__ import annotations

from fractions import Fraction

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from ..core.controllers import (Lane, Point, add_point, delete_points, lane_points, lanes_for, move_point,  # noqa: E402
                                segment_for, value_text)
from ..core.document import Document  # noqa: E402
from ..core.model import CC, Segment, Track  # noqa: E402
from ..core.quantize import snap as snap_to  # noqa: E402
from ..output.transport import Transport  # noqa: E402
from . import ruler  # noqa: E402
from .follow import follow_center  # noqa: E402
from .icons import themed  # noqa: E402
from .keys import PRIMARY_MASK  # noqa: E402
from .note_editing import DEFAULT_SNAP, FREE_GRID, SNAPS  # noqa: E402
from .theme import PLAYHEAD, group_color, is_dark  # noqa: E402
from .toolbar import snap_buttons  # noqa: E402

SCALE_W = 58  # colonna dei valori a sinistra
X0 = SCALE_W + 8  # x dell'inizio della prima misura: un punto sulla misura 1 resta intero, non sotto la colonna
SEG_H = 6  # banda dei segmenti sotto il righello, come nella griglia
TOP = ruler.RULER_H + SEG_H
MARGIN = 10  # spazio sopra e sotto l'area dei valori: i punti agli estremi restano interi
DEFAULT_PX_PER_WHOLE = 160.0
POINT_R = 4.5  # raggio di un punto
HIT_PX = 7  # distanza entro cui il mouse prende un punto
CLONE_RGB = (0.55, 0.55, 0.55)


class ControllerView(Gtk.Box):
    """Scheda del Controller Editor (stesse proprietà che la finestra usa per griglia e notazione)."""

    kind = "controllers"
    is_drums = False  # (la finestra lo legge per il menu Composer, che qui resta spento)

    def __init__(self, doc: Document, track: Track, segments: list[Segment], transport: Transport,
                 get_mode=lambda: "select", on_message=lambda _t, error=True: None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.doc, self.track, self.transport = doc, track, transport
        self.segments = list(segments)
        self.get_mode, self.on_message = get_mode, on_message
        song = doc.song
        self.first_bar = min(song.segment_bars(s)[0] for s in segments)
        self.last_bar = max(song.segment_bars(s)[1] for s in segments)
        self.snap: Fraction | None = SNAPS[DEFAULT_SNAP][1]
        self.px_per_whole = DEFAULT_PX_PER_WHOLE
        self.selected: Point | None = None
        self._op: dict | None = None  # gesto in corso: create / move / pending
        self._pointer_x = 0.0
        self.on_snap = lambda: None  # (la finestra lo imposta come per gli altri editor)

        # tendina dei controlli, in alto (scelta dell'utente)
        top = Gtk.Box(spacing=6, margin_start=6, margin_end=6, margin_top=4, margin_bottom=4)
        top.append(Gtk.Label(label="Controller"))
        self.lanes: list[Lane] = []
        self.dropdown = Gtk.DropDown.new_from_strings([])
        self.dropdown.connect("notify::selected", lambda *_: self._lane_changed())
        top.append(self.dropdown)
        self.value_label = Gtk.Label(hexpand=True, xalign=1.0)  # valore del punto selezionato o in modifica
        top.append(self.value_label)
        self._fill_lanes(None)

        # barra in basso: Snap e zoom, come nella griglia
        bar = Gtk.Box(spacing=2, margin_start=6, margin_end=6, margin_top=2, margin_bottom=2, halign=Gtk.Align.END)
        snap = snap_buttons(self.snap, self.set_snap)
        self.snap_box = snap
        snap.set_margin_end(12)
        bar.append(snap)
        for icon, step in (("zoom-out-symbolic", 1 / 1.25), ("zoom-in-symbolic", 1.25)):
            b = Gtk.Button(icon_name=themed(icon), tooltip_text="Zoom")
            b.connect("clicked", lambda _b, s=step: self.zoom(s, None))
            b.add_css_class("flat")
            b.set_focus_on_click(False)
            bar.append(b)

        self.hadj = Gtk.Adjustment(step_increment=40, page_increment=400)
        self.hadj.connect("value-changed", lambda *_: self.area.queue_draw())
        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True, focusable=True)
        self.area.set_draw_func(self.draw)
        self.area.connect("resize", self._on_resize)
        self._fitted = False
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll.connect("scroll", self.on_scroll)
        self.area.add_controller(scroll)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, _y: setattr(self, "_pointer_x", x))
        self.area.add_controller(motion)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self.on_drag_begin)
        drag.connect("drag-update", self.on_drag_update)
        drag.connect("drag-end", self.on_drag_end)
        self.area.add_controller(drag)
        right = Gtk.GestureClick(button=3)  # tasto destro su un punto: lo cancella
        right.connect("pressed", self.on_right_click)
        self.area.add_controller(right)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        self.area.add_controller(keys)

        self.append(top)
        self.append(Gtk.Separator())
        self.append(self.area)
        self.append(Gtk.Scrollbar(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.hadj))
        self.append(Gtk.Separator())
        self.append(bar)

        self._cache()
        doc.subscribe(self.on_doc_changed)
        self._timer = GLib.timeout_add(33, self.on_tick)

    # --- proprietà lette dalla finestra --------------------------------------

    @property
    def key(self) -> tuple:
        return ("controllers", self.track.id, self.first_bar, self.last_bar)

    @property
    def tracks(self) -> list:
        return [self.track]

    @property
    def edit_tracks(self) -> list:
        return [self.track]

    @property
    def lane(self) -> Lane:
        return self.lanes[min(self.dropdown.get_selected(), len(self.lanes) - 1)]

    # --- controlli della tendina ----------------------------------------------

    def _fill_lanes(self, keep: Lane | None) -> None:
        """Riempie la tendina (fissi + presenti nei segmenti) tenendo scelto `keep` se c'è ancora."""
        lanes = lanes_for(self.doc.song, self._alive_segments())
        if lanes == self.lanes:
            return
        self.lanes = lanes
        self._filling = True  # niente _lane_changed mentre si rifà la lista
        self.dropdown.set_model(Gtk.StringList.new([lane.name for lane in lanes]))
        self.dropdown.set_selected(lanes.index(keep) if keep in lanes else 0)
        self._filling = False

    def _lane_changed(self) -> None:
        if getattr(self, "_filling", False):
            return
        self.selected = None
        self._cache()
        self._show_value(None)
        self.area.queue_draw()

    def _alive_segments(self) -> list[Segment]:
        """I segmenti aperti che sono ancora nella traccia (un Undo può averne tolto qualcuno)."""
        return [s for s in self.segments if s in self.track.segments]

    def _cache(self) -> None:
        """Punti del controllo scelto e note della traccia, ricalcolati solo quando cambia il documento."""
        song = self.doc.song
        self.points = lane_points(song, self._alive_segments(), self.lane)
        start, end = song.meters.bar_start(self.first_bar), song.meters.bar_start(self.last_bar)
        self.notes = [p for p in song.placed_notes(self.track) if p.start < end and p.end > start]
        pitches = [p.midi for p in self.notes]
        self.pitch_range = (min(pitches) - 2, max(pitches) + 2) if pitches else (48, 84)

    # --- geometria -------------------------------------------------------------

    @property
    def origin(self) -> float:
        return float(self.doc.song.meters.bar_start(self.first_bar))

    @property
    def end(self) -> float:
        return float(self.doc.song.meters.bar_start(self.last_bar))

    def x_of(self, pos) -> float:
        return X0 + (float(pos) - self.origin) * self.px_per_whole - self.hadj.get_value()

    def pos_of(self, x: float) -> Fraction:
        return Fraction(self.origin + (x - X0 + self.hadj.get_value()) / self.px_per_whole).limit_denominator(1920)

    def y_of(self, value: float) -> float:
        """Altezza del valore: il massimo in alto, il minimo in basso."""
        lane, h = self.lane, self.area.get_height()
        return TOP + MARGIN + (lane.high - value) / (lane.high - lane.low) * (h - TOP - 2 * MARGIN)

    def value_of(self, y: float) -> int:
        lane, h = self.lane, self.area.get_height()
        frac = (y - TOP - MARGIN) / max(h - TOP - 2 * MARGIN, 1)
        return lane.clamp(round(lane.high - frac * (lane.high - lane.low)))

    def snapped(self, pos: Fraction) -> Fraction:
        """Posizione agganciata allo Snap (Off: su 1/128), contata dall'inizio della misura come nella griglia."""
        return snap_to(pos, self.snap or FREE_GRID, self.doc.song.meters)

    def set_snap(self, value: Fraction | None) -> None:
        self.snap = value
        self.area.queue_draw()

    def update_adjustments(self) -> None:
        w = self.area.get_width()
        content = (self.end - self.origin) * self.px_per_whole + 40
        self.hadj.configure(self.hadj.get_value(), 0, max(content, 1), 40, 400, max(w - SCALE_W, 1))

    def _on_resize(self, *_a) -> None:
        self.update_adjustments()
        if not self._fitted and self.area.get_width() > SCALE_W:  # all'apertura le misure riempiono la larghezza
            self._fitted = True
            span, width = self.end - self.origin, self.area.get_width() - SCALE_W - 20
            if span > 0 and width > 0:
                self.px_per_whole = min(max(width / span, 20.0), 4000.0)
                self.update_adjustments()
                self.hadj.set_value(0)

    def zoom(self, factor: float, anchor_x: float | None) -> None:
        ax = anchor_x if anchor_x is not None else (self.area.get_width() + SCALE_W) / 2
        pos = (ax - SCALE_W + self.hadj.get_value()) / self.px_per_whole
        self.px_per_whole = min(max(self.px_per_whole * factor, 20.0), 4000.0)
        self.update_adjustments()
        self.hadj.set_value(pos * self.px_per_whole - (ax - SCALE_W))
        self.area.queue_draw()

    def zoom_step(self, direction: int) -> None:
        """View › Zoom: +1 ingrandisce, -1 rimpicciolisce, 0 torna allo zoom normale."""
        self.zoom(DEFAULT_PX_PER_WHOLE / self.px_per_whole if direction == 0 else 1.25 ** direction, None)

    def scroll_to_playhead(self) -> None:
        pos = float(self.doc.song.tempos.position(self.transport.position))
        page = self.hadj.get_page_size()
        self.hadj.set_value(min(max((pos - self.origin) * self.px_per_whole - page * 0.15, 0),
                                max(self.hadj.get_upper() - page, 0)))

    def on_scroll(self, ctrl: Gtk.EventControllerScroll, dx: float, dy: float) -> bool:
        if ctrl.get_current_event_state() & PRIMARY_MASK:
            self.zoom(1.15 if dy < 0 else 1 / 1.15, self._pointer_x)
        else:  # rotella: avanti/indietro lungo la timeline
            self.hadj.set_value(self.hadj.get_value() + (dy + dx) * 40)
        return True

    # --- mouse e tastiera ----------------------------------------------------

    def point_at(self, x: float, y: float) -> Point | None:
        """Il punto più vicino al mouse, entro HIT_PX."""
        best, best_d = None, HIT_PX
        for p in self.points:
            d = max(abs(self.x_of(p.pos) - x), abs(self.y_of(p.event.value) - y))
            if d <= best_d:
                best, best_d = p, d
        return best

    def _editable(self, p: Point) -> bool:
        if p.segment.clone_of is not None:
            self.on_message("This point is in a clone: edit it in the original segment.")
            return False
        return True

    def on_drag_begin(self, _g, x: float, y: float) -> None:
        self.area.grab_focus()
        self._op = None
        if y <= TOP:  # righello: sposta il punto di play
            if x > SCALE_W:
                pos = self.snapped(self.pos_of(x))
                self.transport.seek(self.doc.song.tempos.seconds(max(pos, Fraction(0))))
                self.area.queue_draw()
            return
        if x <= SCALE_W:
            return
        hit = self.point_at(x, y)
        if hit is not None:
            self.selected = hit
            self._show_value(hit.event.value)
            if self.get_mode() == "delete":  # strumento Delete: il click cancella
                self._delete(hit)
                return
            self._op = {"kind": "pending", "point": hit, "x0": x, "y0": y}
        elif self.get_mode() != "delete":  # spazio vuoto: nuovo punto (al rilascio)
            pos = self.snapped(self.pos_of(x))
            self.selected = None
            self._op = {"kind": "create", "x0": x, "y0": y, "pos": pos, "value": self.value_of(y),
                        "seg": segment_for(self.doc.song, self._alive_segments(), pos)}
            self._show_value(self._op["value"])
        self.area.queue_draw()

    def on_drag_update(self, _g, dx: float, dy: float) -> None:
        op = self._op
        if op is None:
            return
        x, y = op["x0"] + dx, op["y0"] + dy
        if op["kind"] == "pending" and (abs(dx) >= 3 or abs(dy) >= 3):
            op["kind"] = "move"
        if op["kind"] == "move":
            op["pos"], op["value"] = self.snapped(self.pos_of(x)), self.value_of(y)
        elif op["kind"] == "create":  # trascinando prima di lasciare si sceglie meglio dove e quanto
            op["pos"], op["value"] = self.snapped(self.pos_of(x)), self.value_of(y)
            op["seg"] = segment_for(self.doc.song, self._alive_segments(), op["pos"])
        if "value" in op:
            self._show_value(op["value"])
        self.area.queue_draw()

    def on_drag_end(self, _g, _dx: float, _dy: float) -> None:
        op, self._op = self._op, None
        if op is None:
            return
        song = self.doc.song
        if op["kind"] == "create":
            if op["seg"] is None:
                self.on_message("Points go inside a segment (not a clone) of the selected ones.")
            else:
                command = add_point(song, op["seg"], self.lane, op["pos"], op["value"])
                if command is not None:
                    self.doc.execute(command)
                    self.selected = next((p for p in self.points if p.pos == op["pos"]), None)
        elif op["kind"] == "move" and self._editable(op["point"]):
            command = move_point(song, op["point"], self.lane, op["pos"], op["value"])
            if command is not None:
                self.doc.execute(command)
                # l'evento spostato è una copia con lo stesso id: la selezione lo ritrova
                self.selected = next((p for p in self.points if p.event.id == op["point"].event.id), None)
        self.area.queue_draw()

    def on_right_click(self, _g, _n: int, x: float, y: float) -> None:
        hit = self.point_at(x, y) if x > SCALE_W and y > TOP else None
        if hit is not None:
            self._delete(hit)

    def on_key(self, _c, keyval: int, _code: int, _state: Gdk.ModifierType) -> bool:
        """Canc / Backspace: cancella il punto selezionato."""
        if Gdk.keyval_name(keyval) in ("Delete", "BackSpace", "KP_Delete") and self.selected is not None:
            self._delete(self.selected)
            return True
        return False

    def _delete(self, point: Point) -> None:
        """Cancella un punto (non di un clone); lo usa anche il tasto Canc della finestra."""
        if not self._editable(point):
            return
        command = delete_points([point])
        if command is not None:
            self.doc.execute(command)
        self.selected = None
        self._show_value(None)

    def _show_value(self, value: int | None) -> None:
        """In alto a destra: il valore del punto selezionato o in modifica."""
        self.value_label.set_label("" if value is None else f"{self.lane.name}: {value_text(self.lane, value)}")

    # --- aggiornamenti -------------------------------------------------------

    def on_doc_changed(self, _doc: Document) -> None:
        if self.track not in self.doc.song.tracks:  # traccia cancellata: la finestra chiude la scheda
            return
        self._fill_lanes(self.lane)
        self._cache()
        if self.selected is not None:  # stessa selezione dopo la modifica (gli eventi cambiati tengono l'id)
            self.selected = next((p for p in self.points if p.event.id == self.selected.event.id), None)
        self.area.queue_draw()

    def on_tick(self) -> bool:
        pos = self.transport.position
        if pos != getattr(self, "_last_pos", None):
            self._last_pos = pos
            if self.transport.state.value == "playing":  # il punto di play arriva al centro e ci resta
                follow_center(self.hadj, (float(self.doc.song.tempos.position(pos)) - self.origin) * self.px_per_whole)
            self.area.queue_draw()
        return GLib.SOURCE_CONTINUE

    def shutdown(self) -> None:
        """Da chiamare quando la scheda viene chiusa."""
        GLib.source_remove(self._timer)
        self.doc.unsubscribe(self.on_doc_changed)

    # --- disegno ---------------------------------------------------------------

    def draw(self, _area, cr, w: int, h: int) -> None:
        dark = is_dark(self.area)
        song, lane = self.doc.song, self.lane
        line = (1, 1, 1) if dark else (0, 0, 0)
        cr.set_source_rgb(*((0.17, 0.17, 0.19) if dark else (0.97, 0.97, 0.98)))
        cr.rectangle(SCALE_W, TOP, w, h)
        cr.fill()

        # fuori dai segmenti aperti: più scuro (lì non si mettono punti)
        alive = self._alive_segments()
        cr.set_source_rgba(*line, 0.06)
        cuts = sorted(song.segment_span(s) for s in alive)
        x = SCALE_W
        for a, b in cuts + [(Fraction(10 ** 6), Fraction(10 ** 6))]:
            xa = self.x_of(a)
            if xa > x:
                cr.rectangle(x, TOP, xa - x, h)
                cr.fill()
            x = max(x, self.x_of(b))

        # linee verticali: stanghette, movimenti, Snap (come nella griglia)
        meters = song.meters
        bar = meters.bar_at(Fraction(self.origin + max(self.hadj.get_value(), 0) / self.px_per_whole)
                            .limit_denominator(1 << 16))
        while bar < self.last_bar:
            start = meters.bar_start(bar)
            if self.x_of(start) > w:
                break
            ts = meters.at(bar)
            sub = self.snap or Fraction(1, 16)
            if self.px_per_whole * float(sub) < 6:  # troppo fitte: solo i movimenti
                sub = ts.beat
            for i in range((ts.bar_length / sub).__ceil__()):
                xi = round(self.x_of(start + sub * i))
                cr.set_source_rgba(*line, 0.45 if i == 0 else 0.18 if (sub * i) % ts.beat == 0 else 0.07)
                cr.rectangle(xi, TOP, 1, h)
                cr.fill()
            bar += 1

        # linee orizzontali: metà e quarti; per pitch bend e pan la linea del centro più marcata
        for frac in (0.25, 0.5, 0.75):
            v = lane.low + (lane.high - lane.low) * frac
            cr.set_source_rgba(*line, 0.12)
            cr.rectangle(SCALE_W, round(self.y_of(v)), w, 1)
            cr.fill()
        if lane.low < 0 or (lane.kind == CC and lane.number == 10):
            cr.set_source_rgba(*line, 0.3)
            cr.rectangle(SCALE_W, round(self.y_of(lane.default)), w, 1)
            cr.fill()

        # note della traccia, in chiaro sullo sfondo (solo riferimento: dove iniziano e finiscono)
        lo, hi = self.pitch_range
        for p in self.notes:
            x0, x1 = self.x_of(p.start), self.x_of(p.end)
            if x1 < SCALE_W or x0 > w:
                continue
            y = TOP + MARGIN + (hi - p.midi) / max(hi - lo, 1) * (h - TOP - 2 * MARGIN)
            r, g, b = group_color(song, p.segment.group_id)
            cr.set_source_rgba(r, g, b, 0.28)
            cr.rectangle(max(x0, SCALE_W), y - 1.5, max(x1 - max(x0, SCALE_W) - 1, 2), 3)
            cr.fill()

        self._draw_points(cr, w, song)
        self._draw_ruler(cr, w, dark)
        self._draw_scale(cr, h, dark)

        # punto di play
        x = self.x_of(song.tempos.position(self.transport.position))
        if SCALE_W <= x <= w:
            cr.set_source_rgb(*PLAYHEAD)
            cr.rectangle(x, 0, 1.5, h)
            cr.fill()

    def _draw_points(self, cr, w: int, song) -> None:
        """Linea a gradini e punti del controllo; il punto in modifica nella posizione nuova."""
        op = self._op
        moving = op["point"].event if op and op["kind"] == "move" else None
        shown = [(p.pos, p.event.value, p) for p in self.points if p.event is not moving]
        if moving is not None:
            shown.append((op["pos"], op["value"], op["point"]))
        if op and op["kind"] == "create":
            shown.append((op["pos"], op["value"], None))
        shown.sort(key=lambda s: s[0])
        # gradini, segmento per segmento: dal punto fino al successivo, o alla fine del suo segmento
        for i, (pos, value, p) in enumerate(shown):
            seg = p.segment if p is not None else op.get("seg")
            seg_end = song.segment_span(seg)[1] if seg is not None else pos
            nxt = shown[i + 1][0] if i + 1 < len(shown) else seg_end
            x0, x1 = self.x_of(pos), self.x_of(min(nxt, seg_end))
            rgb = CLONE_RGB if seg is not None and seg.clone_of else group_color(song, seg.group_id) if seg else (1, .2, .2)
            r, g, b = rgb
            cr.set_source_rgba(r * 0.7, g * 0.7, b * 0.7, 0.9)
            cr.set_line_width(2)
            y = self.y_of(value)
            cr.move_to(x0, y)
            cr.line_to(max(x1, x0), y)
            if i + 1 < len(shown) and nxt <= seg_end:  # salto verticale al punto dopo
                cr.line_to(max(x1, x0), self.y_of(shown[i + 1][1]))
            cr.stroke()
        for pos, value, p in shown:
            x, y = self.x_of(pos), self.y_of(value)
            if x < SCALE_W - POINT_R or x > w + POINT_R:
                continue
            seg = p.segment if p is not None else op.get("seg")
            if seg is None:  # nuovo punto fuori dai segmenti: rosso (non verrà creato)
                rgb = (0.95, 0.2, 0.2)
            else:
                rgb = CLONE_RGB if seg.clone_of else group_color(song, seg.group_id)
            r, g, b = rgb
            selected = p is not None and self.selected is not None and p.event.id == self.selected.event.id
            cr.arc(x, y, POINT_R + (1.5 if selected else 0), 0, 6.2832)
            cr.set_source_rgb(r * 0.55, g * 0.55, b * 0.55) if selected else cr.set_source_rgb(r, g, b)
            cr.fill_preserve()
            cr.set_source_rgb(r * 0.3, g * 0.3, b * 0.3)
            cr.set_line_width(1.5)
            cr.stroke()

    def _draw_ruler(self, cr, w: int, dark: bool) -> None:
        song = self.doc.song
        bg, _fg = ruler.ruler_colors(dark)
        cr.set_source_rgb(*bg)
        cr.rectangle(0, 0, w, TOP)
        cr.fill()
        for seg in self.track.segments:  # banda dei segmenti della traccia, come nella griglia
            s0, s1 = song.segment_span(seg)
            x0, x1 = self.x_of(s0), self.x_of(s1)
            cr.set_source_rgb(*group_color(song, seg.group_id))
            cr.rectangle(max(x0, SCALE_W), ruler.RULER_H, max(x1 - max(x0, SCALE_W), 0), SEG_H)
            cr.fill()
        ruler.draw_ruler(cr, SCALE_W, 0, w - SCALE_W, ruler.RULER_H, song, self.first_bar, self.last_bar,
                         self.x_of, dark)

    def _draw_scale(self, cr, h: int, dark: bool) -> None:
        """Colonna dei valori a sinistra: massimo, metà, minimo (pitch bend in semitoni con la ruota a ±2)."""
        lane = self.lane
        cr.set_source_rgb(*((0.25, 0.25, 0.28) if dark else (1, 1, 1)))
        cr.rectangle(0, TOP, SCALE_W, h)
        cr.fill()
        cr.select_font_face("sans-serif")
        cr.set_font_size(10)
        cr.set_source_rgb(*((0.85, 0.85, 0.85) if dark else (0.3, 0.3, 0.3)))
        if lane.low < 0:
            marks = [(lane.high, "+2 st"), (0, "0"), (lane.low, "-2 st")]  # trattino semplice: c'è in ogni font
        else:
            marks = [(lane.high, str(lane.high)), ((lane.high + lane.low + 1) // 2, str((lane.high + 1) // 2)),
                     (lane.low, str(lane.low))]
        for value, text in marks:
            ext = cr.text_extents(text)
            cr.move_to(SCALE_W - ext.width - 6, self.y_of(value) - ext.y_bearing - ext.height / 2)
            cr.show_text(text)
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.6)
        cr.rectangle(SCALE_W - 1, TOP, 1, h)
        cr.fill()
