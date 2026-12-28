"""Fresh loopback HTTPS server for adapter tests. Never modifies system trust."""
import ssl
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.subprocess_no_window import hidden_window_kwargs


def localhost_tls(root, openssl, env):
    cert = root / "tls.pem"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with TemporaryDirectory(dir=root) as scratch:
        key = Path(scratch) / "tls.key"
        config = Path(scratch) / "openssl.cnf"
        config.write_text("[req]\ndistinguished_name=dn\n[dn]\n", encoding="ascii")
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-config", config, "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", key, "-out", cert], cwd=root, env=env, timeout=30, check=True,
                       stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **hidden_window_kwargs())
        context.load_cert_chain(cert, key)
    return context, cert
