"""Host name -> adapter. Only compression hosts live here; there is no router, no tether, no provider."""
from . import claude_code, codex, gemini, opencode

HOSTS = {m.HOST.name: m.HOST for m in (claude_code, codex, gemini, opencode)}
