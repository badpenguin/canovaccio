"""Server MCP di Canovaccio (File > MCP Server (localhost), 2026-12-21, decisioni dell'utente).

Un client MCP (es. Claude Code) si collega a http://127.0.0.1:MCP_PORT/mcp e modifica il brano aperto:
note, tracce, accordi, stili, tempo e tonalità, volumi, play/stop. Ogni modifica è un passo di Ctrl+Z.

- `tools`: gli strumenti MCP sul brano aperto (senza GTK, coperti dai test);
- `protocol`: i messaggi JSON-RPC di MCP (initialize, tools/list, tools/call), senza GTK;
- `server`: il server HTTP (libsoup 3, nel giro principale di GLib: niente thread).

Decisioni dell'utente (2026-12-21):
- il server sta dentro Canovaccio (trasporto MCP "Streamable HTTP"), non un processo a parte: un client che
  avvia un processo suo (stdio) non può collegarsi alla finestra già aperta;
- opzione nel menu File, spenta di default; accesa, resta accesa anche ai riavvii (preferenze);
- solo su localhost e senza token, con tre controlli contro le pagine web: Origin assente, Host locale,
  Content-Type JSON (vedi `server`);
- solo comandi sul brano aperto: niente salvataggi, esportazioni o file scritti.
"""

MCP_PORT = 47113  # porta fissa (il client la deve conoscere); scelta poco usata, 2026-12-21
MCP_PATH = "/mcp"  # percorso dell'endpoint, come negli esempi della specifica MCP
