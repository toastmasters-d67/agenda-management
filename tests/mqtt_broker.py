"""A small MQTT 5 broker for tests: what the badge protocol needs from EMQX, no more.

Two TLS listeners, as in README「EMQX 要有的設定」: the platform comes in with
a client certificate, a badge with username = serial, client id = deviceId and
its JWT as the password, and may only use its own topics. QoS 1, retained
messages, and the reason codes that matter (0x10 = nobody is subscribed).
"""
import datetime
import ipaddress
import socket
import ssl
import struct
import threading

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID


def make_keys(d):
    """ca / emqx / backend certificates and the JWT key pair, as files in `d`."""
    def name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    def save(path, key):
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    for cn in ("ca", "emqx", "backend"):
        key = ca_key if cn == "ca" else ec.generate_private_key(ec.SECP256R1())
        b = (x509.CertificateBuilder().subject_name(name(cn)).issuer_name(name("ca"))
             .public_key(key.public_key()).serial_number(x509.random_serial_number())
             .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
             .add_extension(x509.BasicConstraints(ca=cn == "ca", path_length=None), critical=True)
             .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False))
        (d / f"{cn}.crt").write_bytes(b.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
        save(d / f"{cn}.key", key)
    save(d / "jwt.pem", rsa.generate_private_key(65537, 2048))
    return d


def _vbi(n):
    out = b""
    while True:
        n, b = divmod(n, 128)
        out += bytes([b | (128 if n else 0)])
        if not n:
            return out


def _str(s):
    b = s.encode()
    return struct.pack(">H", len(b)) + b


def _stop_listening(srv):
    """On Linux, close() alone keeps the port taken while another thread sits in accept()."""
    try:
        srv.shutdown(socket.SHUT_RDWR)
    except OSError:          # Windows and macOS: a listener has nothing to shut down
        pass
    srv.close()


def _matches(pattern, topic):
    p, t = pattern.split("/"), topic.split("/")
    return len(p) == len(t) and all(a in ("+", b) for a, b in zip(p, t))


class _Client:
    def __init__(self, sock, is_platform):
        self.sock, self.is_platform, self.sn, self.subs, self.mid = sock, is_platform, None, [], 0
        self.lock = threading.Lock()

    def send(self, head, body):
        with self.lock:
            self.sock.sendall(bytes([head]) + _vbi(len(body)) + body)

    def deliver(self, topic, payload, retain):
        self.mid = self.mid % 60000 + 1
        self.send(0x32 | (1 if retain else 0), _str(topic) + struct.pack(">H", self.mid) + b"\0" + payload)


class Broker:
    def __init__(self, keys):
        self.keys = keys
        self.public_key = serialization.load_pem_private_key((keys / "jwt.pem").read_bytes(), None).public_key()
        self.retained, self.log, self.clients = {}, [], []
        self.answer = "normal"      # or "silent" (no PUBACK), or a reason code to refuse with
        self._lock = threading.RLock()
        self._servers = []
        self.platform_port = self._listen(True)
        self.badge_port = self._listen(False)

    def _listen(self, platform, port=0):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.keys / "emqx.crt", self.keys / "emqx.key")
        if platform:
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(self.keys / "ca.crt")
        srv = socket.create_server(("127.0.0.1", port))
        self._servers.append(srv)

        def accept():
            while True:
                try:
                    raw, _ = srv.accept()
                except OSError:
                    return
                threading.Thread(target=self._serve, args=(ctx, raw, platform), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()
        return srv.getsockname()[1]

    def _serve(self, ctx, raw, platform):
        c = None
        try:
            sock = ctx.wrap_socket(raw, server_side=True)
            c, f = _Client(sock, platform), sock.makefile("rb")
            while (head := f.read(1)):
                n = shift = 0
                while True:
                    b = f.read(1)[0]
                    n |= (b & 127) << shift
                    shift += 7
                    if b < 128:
                        break
                if not self._packet(c, head[0], f.read(n)):
                    break
        except (OSError, IndexError, ValueError):
            pass
        finally:
            with self._lock:
                if c in self.clients:
                    self.clients.remove(c)
            raw.close()
            if c:
                c.sock.close()

    def _packet(self, c, head, body):
        pos = 0

        def take(n):
            nonlocal pos
            pos += n
            return body[pos - n:pos]

        def string():
            return take(struct.unpack(">H", take(2))[0])

        def props():
            take(take(1)[0])        # never longer than 127 bytes here
        kind = head >> 4
        if kind == 1:                                   # CONNECT
            string(), take(1)
            flags = take(1)[0]
            take(2), props()
            client_id = string().decode()
            user = string().decode() if flags & 0x80 else ""
            password = string().decode() if flags & 0x40 else ""
            ok = c.is_platform or self._badge_may_connect(client_id, user, password)
            c.send(0x20, b"\0" + (b"\0" if ok else b"\x87") + b"\0")
            c.sn = user
            with self._lock:
                self.clients += [c] if ok else []
            return ok
        if kind == 8:                                   # SUBSCRIBE
            mid = take(2)
            props()
            codes = b""
            while pos < len(body):
                pattern = string().decode()
                take(1)
                ok = c.is_platform or pattern in (f"v1/products/name-badge/devices/{c.sn}/config/set",
                                                  f"v1/products/name-badge/devices/{c.sn}/commands/request")
                codes += b"\1" if ok else b"\x87"
                c.subs += [pattern] if ok else []
            c.send(0x90, mid + b"\0" + codes)
            with self._lock:
                for topic, payload in list(self.retained.items()):
                    if any(_matches(p, topic) for p in c.subs):
                        c.deliver(topic, payload, True)
        elif kind == 3:                                 # PUBLISH, always QoS 1 here
            topic, mid = string().decode(), take(2)
            props()
            self._publish(c, topic, mid, body[pos:], bool(head & 1))
        elif kind == 12:                                # PINGREQ
            c.send(0xD0, b"")
        return kind != 14                               # DISCONNECT

    def _badge_may_connect(self, client_id, user, token):
        try:
            claims = jwt.decode(token, self.public_key, algorithms=["RS256"], audience="emqx",
                                issuer="name-badge-backend")
        except jwt.InvalidTokenError:
            return False
        return claims["sub"] == user and claims["deviceId"] == client_id

    def _publish(self, c, topic, mid, payload, retain):
        if not c.is_platform and topic not in (f"v1/products/name-badge/devices/{c.sn}/config/ack",
                                               f"v1/products/name-badge/devices/{c.sn}/commands/result",
                                               f"device/{c.sn}/report"):
            return c.send(0x40, mid + b"\x87\0")
        if c.is_platform:
            if isinstance(self.answer, int):
                return c.send(0x40, mid + bytes([self.answer]) + b"\0")
            with self._lock:
                self.log.append((topic, payload, retain))
        with self._lock:
            if retain:
                self.retained.pop(topic, None)
                if payload:
                    self.retained[topic] = payload
            to = [x for x in self.clients if any(_matches(p, topic) for p in x.subs)]
            for x in to:
                try:
                    x.deliver(topic, payload, False)
                except OSError:
                    pass
        if not (c.is_platform and self.answer == "silent"):
            c.send(0x40, mid + (b"" if to else b"\x10\0"))      # success may leave the code out

    def drop_platform(self):
        """The broker goes away: no new connections either, until come_back()."""
        _stop_listening(self._servers[0])
        with self._lock:
            for c in [c for c in self.clients if c.is_platform]:
                c.sock.shutdown(socket.SHUT_RDWR)

    def come_back(self):
        srv, old = self._servers, self._servers[0]
        self._listen(True, self.platform_port)
        srv[0] = srv.pop()
        old.close()

    def close(self):
        for s in self._servers:
            _stop_listening(s)
        with self._lock:
            for c in list(self.clients):
                c.sock.close()
