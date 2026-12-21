"""Messaggi JSON-RPC 2.0 di MCP (2026-12-21): initialize, ping, tools/list, tools/call; senza GTK.

Il server HTTP (server.py) passa qui il corpo di ogni POST e rimanda la risposta. Solo strumenti: niente risorse,
prompt, campionamento o notifiche dal server, che a Canovaccio non servono.
"""

from __future__ import annotations

import json

from .. import APP_NAME, __version__
from .tools import Context, call_tool, tool_list

# versioni della specifica MCP che il server accetta, dalla più recente; a un client con una versione diversa si
# risponde con la più recente (la specifica lascia al client decidere se continuare)
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602

INSTRUCTIONS = (
    "Canovaccio is a music editor. These tools read and change the song open in its window; every change is one "
    "undo step and shows up at once. Start with get_song. Bars start at 1; positions and durations are exact "
    "fractions of a whole note (\"1/4\" = quarter note); pitches are note names with octave (C4 = middle C) or MIDI "
    "numbers. To arrange from chords: set_chords (one call per section, with style and section), then "
    "generate_style. Use play to let the user listen."
)


def _error(msg_id, code: int, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": text}}


def _result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def handle(ctx: Context, message) -> dict | None:
    """Un messaggio JSON-RPC (già decodificato) → la risposta, o None per le notifiche e le risposte del client."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
    msg_id = message.get("id")
    method = message.get("method")
    if method is None:  # risposta del client a una nostra richiesta: il server non ne fa, si ignora
        return None
    if "id" not in message:  # notifica (es. notifications/initialized): nessuna risposta
        return None
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(msg_id, INVALID_PARAMS, "params must be an object")
    if method == "initialize":
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(msg_id, {"protocolVersion": version, "capabilities": {"tools": {}},
                                "serverInfo": {"name": APP_NAME.lower(), "title": APP_NAME, "version": __version__},
                                "instructions": INSTRUCTIONS})
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": tool_list()})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(args, dict):
            return _error(msg_id, INVALID_PARAMS, "tools/call needs a name and an arguments object")
        try:
            text, is_error = call_tool(ctx, name, args)
        except Exception as exc:  # noqa: BLE001 — un guasto dello strumento non deve far cadere il server
            text, is_error = f"internal error: {exc!r}", True
        return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": is_error})
    return _error(msg_id, METHOD_NOT_FOUND, f"method not found: {method}")


def handle_body(ctx: Context, body: bytes) -> bytes | None:
    """Il corpo di un POST → il corpo della risposta (JSON), o None se non c'è niente da rispondere (202).
    Accetta anche un array di messaggi (batch delle versioni precedenti della specifica)."""
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return json.dumps(_error(None, PARSE_ERROR, "invalid JSON")).encode()
    if isinstance(message, list):
        replies = [r for r in (handle(ctx, m) for m in message) if r is not None]
        return json.dumps(replies, ensure_ascii=False).encode() if replies else None
    reply = handle(ctx, message)
    return json.dumps(reply, ensure_ascii=False).encode() if reply is not None else None
