"""A real SMTP conversation on 127.0.0.1. Nothing here can reach a mail server."""
from __future__ import annotations

import base64
import datetime as dt
import ipaddress
import socket
import ssl
import threading
import time
from contextlib import suppress


def make_certificate(folder):
    """Self-signed certificate for 127.0.0.1; returns the PEM file (certificate and key)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime(2020, 1, 1)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=365 * 40))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256()))
    path = folder / "smtp-stub.pem"
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return path


class SmtpStub:
    """Threaded server. ``drop_after_data`` reads the whole message and closes without a reply;
    ``drop_at_recipient`` closes before DATA."""

    def __init__(self, *, certificate=None, implicit_tls=False, login=None, refuse=(),
                 drop_after_data=False, drop_at_recipient=False, silent=False, delay=0.0):
        self.login, self.refuse = login, set(refuse)
        self.drop_after_data, self.silent, self.delay = drop_after_data, silent, delay
        self.drop_at_recipient = drop_at_recipient
        self.implicit_tls = implicit_tls
        self.context = None
        if certificate is not None:
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(certificate)
        self.messages, self.commands, self.connections = [], [], 0
        self._closing = threading.Event()

    def __enter__(self):
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(32)
        self.port = self._socket.getsockname()[1]
        self._acceptor = threading.Thread(target=self._accept, daemon=True)
        self._acceptor.start()
        return self

    def __exit__(self, *_):
        self._closing.set()
        # On Linux close() alone leaves accept() waiting, and the HA harness rejects the thread.
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()
        self._acceptor.join(5)

    def _accept(self):
        while True:
            try:
                client, _ = self._socket.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        client.settimeout(20)
        with suppress(OSError, ValueError):
            if self.silent:
                self._closing.wait(20)
                return
            if self.implicit_tls:
                client = self.context.wrap_socket(client, server_side=True)
            self._talk(client)
        with suppress(OSError):
            client.close()

    def _talk(self, client):
        stream = client.makefile("rb")

        def say(line):
            client.sendall(line.encode() + b"\r\n")

        encrypted, sender, recipients = self.implicit_tls, None, []
        say("220 stub ESMTP")
        while line := stream.readline():
            command = line.decode("utf-8", "replace").strip()
            verb = command.split(" ")[0].upper()
            self.commands.append(command)
            if verb == "EHLO":
                features = ["stub"]
                if self.context is not None and not encrypted:
                    features.append("STARTTLS")
                if self.login is not None:
                    features.append("AUTH PLAIN")
                for index, feature in enumerate(features):
                    say(f"250{' ' if index == len(features) - 1 else '-'}{feature}")
            elif verb == "STARTTLS":
                say("220 go ahead")
                client = self.context.wrap_socket(client, server_side=True)
                stream, encrypted = client.makefile("rb"), True
            elif verb == "AUTH":
                _, user, password = base64.b64decode(command.split(" ")[2]).decode().split("\0")
                # A real server may repeat the account in its answer.
                say("235 ok" if (user, password) == self.login else f"535 5.7.8 bad login for {user}")
            elif verb == "MAIL":
                sender, recipients = command, []
                say("250 ok")
            elif verb == "RCPT":
                if self.drop_at_recipient:
                    return
                address = command[command.index("<") + 1:command.index(">")]
                if address in self.refuse:
                    say(f"550 no such user {address}")
                else:
                    recipients.append(address)
                    say("250 ok")
            elif verb == "DATA":
                say("354 send")
                body = []
                while (part := stream.readline()) and part != b".\r\n":
                    body.append(part[1:] if part.startswith(b"..") else part)
                time.sleep(self.delay)
                self.messages.append({"from": sender, "to": recipients, "raw": b"".join(body)})
                if self.drop_after_data:
                    return
                say("250 accepted")
            elif verb == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")
