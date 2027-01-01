"""Loopback-only socket guard for the compression side.

`install()` makes every `connect` in this process refuse any address other than 127.0.0.1 (and ::1) or a Unix socket.
The reaper CLI, the hook forwarder, the MCP shim and the daemon install it at start. No egress, no telemetry."""
import socket

ALLOWED = ("127.0.0.1", "::1", "localhost")
_orig = {}


class Egress(OSError):
    pass


def allowed(address):
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    if isinstance(address, tuple) and address:
        return str(address[0]) in ALLOWED
    return False


def _wrap(name):
    real = getattr(socket.socket, name)

    def guarded(self, address, *a, **kw):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not allowed(address):
            raise Egress("tokenReaper: outbound connection to %r refused (loopback only)" % (address,))
        return real(self, address, *a, **kw)
    guarded.__wrapped__ = real
    return guarded


def install():
    """Idempotent."""
    for name in ("connect", "connect_ex"):
        if name not in _orig:
            _orig[name] = getattr(socket.socket, name)
            setattr(socket.socket, name, _wrap(name))


def uninstall():
    for name, real in list(_orig.items()):
        setattr(socket.socket, name, real)
        _orig.pop(name)
