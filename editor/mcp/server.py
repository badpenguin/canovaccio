"""Server HTTP di MCP ("Streamable HTTP", 2026-12-21): libsoup 3 nel giro principale di GLib, quindi gli strumenti
girano nello stesso thread della finestra e il brano si aggiorna subito, senza lock.

Solo POST con risposte JSON (niente stream SSE: GET risponde 405, come prevede la specifica per chi non li offre).
Ascolta solo su 127.0.0.1 e, senza token (scelta dell'utente), si difende dalle pagine web aperte nel browser,
che possono chiamare indirizzi locali:
- Origin: un browser lo manda sempre nelle richieste da una pagina; un client MCP no → se c'è, 403;
- Host: solo 127.0.0.1 o localhost, contro il DNS rebinding (un dominio esterno fatto puntare a 127.0.0.1) → 403;
- Content-Type: solo application/json, che una pagina non può mandare a un altro sito senza un permesso CORS
  (che qui non si dà mai) → 415.
"""

from __future__ import annotations

import json
import logging
import uuid

import gi

gi.require_version("Soup", "3.0")
from gi.repository import Soup  # noqa: E402

from . import MCP_PATH, MCP_PORT  # noqa: E402
from .protocol import handle_body  # noqa: E402
from .tools import Context  # noqa: E402

log = logging.getLogger(__name__)

MAX_BODY = 4 * 1024 * 1024  # corpo massimo di una richiesta (byte): le note di un brano intero stanno ben sotto


def allowed_host(host: str | None, port: int) -> bool:
    """True se l'header Host indica questo computer (127.0.0.1 o localhost, con la porta giusta o senza)."""
    if not host:
        return False
    return host.lower() in (f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost")


def check_request(method: str, origin: str | None, host: str | None, content_type: str | None,
                  port: int) -> tuple[int, str] | None:
    """Controlli di sicurezza di una richiesta: None se passa, altrimenti (stato HTTP, motivo)."""
    if origin:  # dal browser (anche "null"): mai
        return 403, "requests from web pages are not allowed"
    if not allowed_host(host, port):
        return 403, "only local requests are allowed"
    if method != "POST":
        return 405, "only POST is supported"
    if (content_type or "").split(";")[0].strip().lower() != "application/json":
        return 415, "Content-Type must be application/json"
    return None


def is_initialize(body: bytes) -> bool:
    """Il corpo contiene una richiesta `initialize` (da sola o in un batch): apre una sessione nuova."""
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    messages = message if isinstance(message, list) else [message]
    return any(isinstance(m, dict) and m.get("method") == "initialize" for m in messages)


def check_session(sessions: set[str], session_id: str | None) -> tuple[int, str] | None:
    """Sessione MCP di una richiesta (non initialize): None se va bene, 404 se l'id non è di questo server.
    Una richiesta senza id si accetta ancora (client che non usano le sessioni)."""
    if session_id is None or session_id in sessions:
        return None
    return 404, "unknown or expired MCP session: initialize again"


class McpServer:
    """Il server MCP acceso (File > MCP Server (localhost)); `stop()` lo spegne.

    Sessioni (2026-12-21, dalla prova con Claude Code): `initialize` riceve un `Mcp-Session-Id` nuovo; una richiesta
    con un id che questo server non ha dato (cioè di prima di un riavvio di Canovaccio o di uno spegnimento dal menu)
    riceve 404, e la specifica MCP dice che il client allora rifà initialize e rilegge tools/list. Prima il server non
    aveva sessioni: dopo un riavvio con strumenti nuovi il client continuava con la lista vecchia."""

    def __init__(self, ctx: Context, port: int = MCP_PORT) -> None:
        self.ctx, self.port = ctx, port
        self._server: Soup.Server | None = None
        self._sessions: set[str] = set()  # id dati da questo server (si perdono spegnendolo)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{MCP_PATH}"

    @property
    def running(self) -> bool:
        return self._server is not None

    def start(self) -> None:
        """Si mette in ascolto su 127.0.0.1; se la porta è occupata solleva GLib.Error."""
        if self._server is not None:
            return
        server = Soup.Server()
        server.add_handler(MCP_PATH, self._handle)
        server.listen_local(self.port, Soup.ServerListenOptions.IPV4_ONLY)  # solo 127.0.0.1
        if self.port == 0:  # porta scelta dal sistema (test): quella vera serve a `url` e ai controlli di Host
            self.port = server.get_uris()[0].get_port()
        self._server = server
        log.info("server MCP in ascolto su %s", self.url)

    def stop(self) -> None:
        if self._server is not None:
            self._server.disconnect()
            self._server = None
            log.info("server MCP spento")

    def _handle(self, _server, msg: Soup.ServerMessage, _path: str, _query) -> None:
        """Una richiesta HTTP su /mcp: controlli, poi il messaggio JSON-RPC (protocol.handle_body)."""
        headers = msg.get_request_headers()
        problem = check_request(msg.get_method(), headers.get_one("Origin"), headers.get_one("Host"),
                                headers.get_one("Content-Type"), self.port)
        if problem is not None:
            status, reason = problem
            if status == 405:
                msg.get_response_headers().append("Allow", "POST")
            self._reply(msg, status, reason.encode(), "text/plain")
            return
        body = msg.get_request_body().flatten().get_data() or b""
        if len(body) > MAX_BODY:
            self._reply(msg, 413, b"request too large", "text/plain")
            return
        body = bytes(body)
        if is_initialize(body):  # sessione nuova: il suo id va nell'header della risposta
            session_id = uuid.uuid4().hex
            self._sessions.add(session_id)
            msg.get_response_headers().append("Mcp-Session-Id", session_id)
        else:
            problem = check_session(self._sessions, headers.get_one("Mcp-Session-Id"))
            if problem is not None:
                self._reply(msg, problem[0], problem[1].encode(), "text/plain")
                return
        reply = handle_body(self.ctx, body)
        if reply is None:  # notifiche: accettate, nessun corpo
            msg.set_status(202, None)
            return
        self._reply(msg, 200, reply, "application/json")

    @staticmethod
    def _reply(msg: Soup.ServerMessage, status: int, body: bytes, content_type: str) -> None:
        msg.set_status(status, None)
        msg.set_response(content_type, Soup.MemoryUse.COPY, body)


def start_server(ctx: Context, port: int = MCP_PORT) -> McpServer:
    """Crea e accende il server; GLib.Error se la porta è occupata."""
    server = McpServer(ctx, port)
    server.start()
    return server
