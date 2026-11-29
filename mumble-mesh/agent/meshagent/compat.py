"""Shims so pymumble 1.6.x runs on current Python.

pymumble calls ssl.wrap_socket(), which was removed in Python 3.12. We supply a
replacement built on SSLContext. Peer certificates are not verified: bridge
traffic only travels over NetBird, which already authenticates and encrypts
each hop with WireGuard.
"""
import os
import ssl

os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")

if not hasattr(ssl, "wrap_socket"):
    def _wrap_socket(sock, keyfile=None, certfile=None, ssl_version=None, **_kw):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if certfile:
            ctx.load_cert_chain(certfile, keyfile)
        return ctx.wrap_socket(sock)

    ssl.wrap_socket = _wrap_socket  # type: ignore[attr-defined]

if not hasattr(ssl, "PROTOCOL_TLSv1"):
    ssl.PROTOCOL_TLSv1 = ssl.PROTOCOL_TLS  # type: ignore[attr-defined]
