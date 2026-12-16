"""Minimal PostgreSQL v3 wire-protocol client (Python 3.13 stdlib only)."""

from __future__ import annotations

import base64
from datetime import date, datetime
from decimal import Decimal
import hashlib
import hmac
import json
import math
import os
import re
import socket
import struct
import unicodedata

__all__ = ["PgError", "PgWireConnection", "sql_literal"]

_PG_PROTOCOL_V3 = 196608  # (3 << 16) | 0
_PG_CANCEL_REQUEST_CODE = 80877102
_MAX_BACKEND_MSG_LEN = 64 * 1024 * 1024
_DEFAULT_IO_TIMEOUT = 30.0
_TZ_RE = re.compile(r"^[A-Za-z0-9_/+:-]+$")

# PostgreSQL built-in type OIDs decoded in DataRow
_INT_OIDS = frozenset({20, 21, 23})      # int8, int2, int4
_FLOAT_OIDS = frozenset({700, 701})     # float4, float8
_BOOL_OID = 16
_DATE_OID = 1082
_JSON_OIDS = frozenset({114, 3802})     # json, jsonb


class PgError(Exception):
    """Exception raised when PostgreSQL returns an ErrorResponse or protocol error."""

    def __init__(self, code: str = "", message: str = "", detail: str = "") -> None:
        self.code = code
        self.message = message
        self.detail = detail
        summary = f"[{code}] {message}" if code else message
        if detail:
            summary = f"{summary} ({detail})"
        super().__init__(summary)


def _quote_str(text: str) -> str:
    if "\x00" in text:
        raise ValueError("NUL byte (\\x00) is not allowed in SQL string literals")
    return "'" + text.replace("'", "''") + "'"


def sql_literal(value: object) -> str:
    """Render a Python value as a safe PostgreSQL SQL literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError("Cannot encode NaN or Infinity as a SQL literal")
        return repr(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Cannot encode non-finite Decimal as a SQL literal")
        return str(value)
    if isinstance(value, (datetime, date)):
        return _quote_str(value.isoformat())
    if isinstance(value, (dict, list)):
        return _quote_str(json.dumps(value, ensure_ascii=False, allow_nan=False))
    if isinstance(value, str):
        return _quote_str(value)
    raise TypeError(f"Unsupported SQL literal type: {type(value).__name__}")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    if n == 0:
        return b""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("PostgreSQL connection closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _send_frontend_msg(sock: socket.socket, msg_type: bytes, payload: bytes) -> None:
    frame = msg_type + struct.pack("!I", 4 + len(payload)) + payload
    sock.sendall(frame)


def _read_backend_msg(sock: socket.socket) -> tuple[bytes, bytes]:
    header = _recv_exact(sock, 5)
    msg_type = header[:1]
    (length,) = struct.unpack("!I", header[1:5])
    if length < 4 or length > _MAX_BACKEND_MSG_LEN:
        raise PgError(code="08P01", message=f"Invalid backend message length: {length}")
    payload = _recv_exact(sock, length - 4)
    return msg_type, payload


def _parse_error_response(payload: bytes) -> PgError:
    fields: dict[str, str] = {}
    pos = 0
    end = len(payload)
    while pos < end:
        field_type = payload[pos : pos + 1]
        pos += 1
        if field_type == b"\x00":
            break
        nul = payload.find(b"\x00", pos)
        if nul == -1:
            value = payload[pos:].decode("utf-8", errors="replace")
            pos = end
        else:
            value = payload[pos:nul].decode("utf-8", errors="replace")
            pos = nul + 1
        fields[field_type.decode("ascii", errors="replace")] = value
    return PgError(
        code=fields.get("C", ""),
        message=fields.get("M", "PostgreSQL error"),
        detail=fields.get("D", ""),
    )


def _parse_row_description(payload: bytes) -> list[tuple[str, int, int]]:
    (num_fields,) = struct.unpack("!H", payload[:2])
    pos = 2
    cols: list[tuple[str, int, int]] = []
    for _ in range(num_fields):
        nul = payload.index(b"\x00", pos)
        name = payload[pos:nul].decode("utf-8")
        pos = nul + 1
        _table_oid, _attr_num, type_oid, _type_size, _type_mod, format_code = (
            struct.unpack("!IhIhih", payload[pos : pos + 18])
        )
        pos += 18
        cols.append((name, type_oid, format_code))
    return cols


def _decode_column(text: str, type_oid: int) -> object:
    if type_oid in _INT_OIDS:
        return int(text)
    if type_oid in _FLOAT_OIDS:
        return float(text)
    if type_oid == _BOOL_OID:
        return text == "t"
    if type_oid == _DATE_OID:
        date.fromisoformat(text)
        return text
    if type_oid in _JSON_OIDS:
        return json.loads(text)
    return text


def _decode_data_row(payload: bytes, cols: list[tuple[str, int, int]]) -> dict[str, object]:
    (num_cols,) = struct.unpack("!H", payload[:2])
    if num_cols != len(cols):
        raise PgError(
            code="08P01",
            message=f"DataRow column count {num_cols} does not match RowDescription {len(cols)}",
        )
    pos = 2
    row: dict[str, object] = {}
    for col_name, type_oid, _format_code in cols:
        (col_len,) = struct.unpack("!i", payload[pos : pos + 4])
        pos += 4
        if col_len == -1:
            row[col_name] = None
        elif col_len < -1 or pos + col_len > len(payload):
            raise PgError(code="08P01", message=f"Invalid DataRow column length: {col_len}")
        else:
            raw = payload[pos : pos + col_len]
            pos += col_len
            row[col_name] = _decode_column(raw.decode("utf-8"), type_oid)
    return row


def _saslprep_minimal(password: str) -> bytes:
    # PostgreSQL applies SASLprep (NFKC) before PBKDF2-HMAC-SHA256; ASCII passes unchanged.
    return unicodedata.normalize("NFKC", password).encode("utf-8")


def _parse_scram_kv(message: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in message.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


class PgWireConnection:
    """Lightweight synchronous PostgreSQL v3 wire-protocol connection."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        host: str,
        port: int,
        database: str,
        user: str,
        connect_timeout: float,
    ) -> None:
        self._sock: socket.socket | None = sock
        self.host = host
        self.port = port
        self.database = database
        self.user = user
        self.connect_timeout = connect_timeout
        self.backend_pid: int | None = None
        self.secret_key: int | None = None
        self.server_params: dict[str, str] = {}

    @classmethod
    def connect(
        cls,
        *,
        host: str = "127.0.0.1",
        port: int = 55432,
        database: str = "dau_pilot",
        user: str,
        password: str,
        connect_timeout: float = 5.0,
        timezone: str | None = "UTC",
    ) -> PgWireConnection:
        sock = socket.create_connection((host, port), timeout=connect_timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn = cls(
            sock,
            host=host,
            port=port,
            database=database,
            user=user,
            connect_timeout=connect_timeout,
        )
        try:
            conn._startup_and_auth(user=user, database=database, password=password)
            sock.settimeout(_DEFAULT_IO_TIMEOUT)
            if timezone is not None:
                if not isinstance(timezone, str) or not timezone or not _TZ_RE.fullmatch(timezone):
                    raise ValueError(f"Invalid PostgreSQL timezone: {timezone!r}")
                conn.execute(f"SET TIME ZONE {sql_literal(timezone)}")
        except Exception:
            conn.close()
            raise
        return conn

    def set_socket_timeout(self, timeout: float | None) -> None:
        """Update underlying socket blocking timeout safely."""
        sock = self._require_sock()
        sock.settimeout(timeout)

    def _require_sock(self) -> socket.socket:
        if self._sock is None:
            raise PgError(code="08003", message="PostgreSQL connection is closed")
        return self._sock

    def _startup_and_auth(self, *, user: str, database: str, password: str) -> None:
        sock = self._require_sock()
        params = (
            ("user", user),
            ("database", database),
            ("client_encoding", "UTF8"),
        )
        kv_bytes = b"".join(
            k.encode("utf-8") + b"\x00" + v.encode("utf-8") + b"\x00"
            for k, v in params
        )
        body = struct.pack("!I", _PG_PROTOCOL_V3) + kv_bytes + b"\x00"
        sock.sendall(struct.pack("!I", 4 + len(body)) + body)

        while True:
            msg_type, payload = _read_backend_msg(sock)
            if msg_type == b"R":
                (auth_type,) = struct.unpack("!I", payload[:4])
                if auth_type == 0:
                    continue
                if auth_type == 3:
                    _send_frontend_msg(sock, b"p", password.encode("utf-8") + b"\x00")
                elif auth_type == 5:
                    salt = payload[4:8]
                    inner = (
                        hashlib.md5(password.encode("utf-8") + user.encode("utf-8"))
                        .hexdigest()
                        .encode("ascii")
                    )
                    outer = hashlib.md5(inner + salt).hexdigest()
                    _send_frontend_msg(sock, b"p", ("md5" + outer).encode("ascii") + b"\x00")
                elif auth_type == 10:
                    self._handle_scram_sha256(sock, payload[4:], password)
                else:
                    raise PgError(
                        code="08004",
                        message=f"Unsupported PostgreSQL authentication type: {auth_type}",
                    )
            elif msg_type == b"S":
                self._record_parameter_status(payload)
            elif msg_type == b"K":
                self.backend_pid, self.secret_key = struct.unpack("!II", payload)
            elif msg_type == b"N":
                continue
            elif msg_type == b"E":
                raise _parse_error_response(payload)
            elif msg_type == b"Z":
                break

        if self.server_params.get("standard_conforming_strings") != "on":
            raise PgError(
                code="08P01",
                message="PostgreSQL server must enable standard_conforming_strings=on",
            )

    def _handle_scram_sha256(
        self, sock: socket.socket, mech_bytes: bytes, password: str
    ) -> None:
        mechanisms = [m.decode("ascii", errors="replace") for m in mech_bytes.split(b"\x00") if m]
        if "SCRAM-SHA-256" not in mechanisms:
            raise PgError(
                code="08004",
                message=f"Server offered unsupported SASL mechanisms: {mechanisms}",
            )

        client_nonce = base64.b64encode(os.urandom(18)).decode("ascii")
        gs2_header = "n,,"
        client_first_bare = f"n=,r={client_nonce}"
        client_first_bytes = (gs2_header + client_first_bare).encode("utf-8")

        initial_payload = (
            b"SCRAM-SHA-256\x00"
            + struct.pack("!i", len(client_first_bytes))
            + client_first_bytes
        )
        _send_frontend_msg(sock, b"p", initial_payload)

        msg_type, payload = _read_backend_msg(sock)
        if msg_type == b"E":
            raise _parse_error_response(payload)
        if msg_type != b"R" or struct.unpack("!I", payload[:4])[0] != 11:
            raise PgError(code="08P01", message="Expected AuthenticationSASLContinue")

        server_first_msg = payload[4:].decode("utf-8")
        sf = _parse_scram_kv(server_first_msg)
        server_nonce = sf.get("r", "")
        salt_b64 = sf.get("s", "")
        iters_str = sf.get("i", "")
        if not server_nonce.startswith(client_nonce) or not salt_b64 or not iters_str:
            raise PgError(code="08P01", message="Invalid SCRAM-SHA-256 server-first-message")

        salt = base64.b64decode(salt_b64)
        iters = int(iters_str)
        if iters <= 0:
            raise PgError(code="08P01", message="Invalid SCRAM-SHA-256 iteration count")

        salted_password = hashlib.pbkdf2_hmac(
            "sha256", _saslprep_minimal(password), salt, iters
        )
        client_key = hmac.new(salted_password, b"Client Key", hashlib.sha256).digest()
        stored_key = hashlib.sha256(client_key).digest()

        channel_binding = base64.b64encode(gs2_header.encode("ascii")).decode("ascii")
        client_final_no_proof = f"c={channel_binding},r={server_nonce}"
        auth_message = (
            f"{client_first_bare},{server_first_msg},{client_final_no_proof}".encode("utf-8")
        )
        client_sig = hmac.new(stored_key, auth_message, hashlib.sha256).digest()
        client_proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
        proof_b64 = base64.b64encode(client_proof).decode("ascii")
        client_final_bytes = f"{client_final_no_proof},p={proof_b64}".encode("utf-8")
        _send_frontend_msg(sock, b"p", client_final_bytes)

        msg_type, payload = _read_backend_msg(sock)
        if msg_type == b"E":
            raise _parse_error_response(payload)
        if msg_type != b"R" or struct.unpack("!I", payload[:4])[0] != 12:
            raise PgError(code="08P01", message="Expected AuthenticationSASLFinal")

        server_final_msg = payload[4:].decode("utf-8")
        sfinal = _parse_scram_kv(server_final_msg)
        if "e" in sfinal:
            raise PgError(code="28P01", message=f"SCRAM-SHA-256 error: {sfinal['e']}")
        server_sig_b64 = sfinal.get("v", "")
        if not server_sig_b64:
            raise PgError(code="08P01", message="Missing SCRAM-SHA-256 server signature")

        server_key = hmac.new(salted_password, b"Server Key", hashlib.sha256).digest()
        expected_sig = hmac.new(server_key, auth_message, hashlib.sha256).digest()
        if not hmac.compare_digest(base64.b64decode(server_sig_b64), expected_sig):
            raise PgError(code="28P01", message="SCRAM-SHA-256 server signature mismatch")

    def _record_parameter_status(self, payload: bytes) -> None:
        parts = payload.split(b"\x00", 2)
        if len(parts) >= 2:
            name = parts[0].decode("utf-8", errors="replace")
            val = parts[1].decode("utf-8", errors="replace")
            self.server_params[name] = val

    def execute(self, sql: str, *, max_rows: int | None = None) -> tuple[str | None, list[dict]]:
        """Execute SQL via Simple Query protocol and return (command_tag, rows)."""
        if "\x00" in sql:
            raise ValueError("NUL byte (\\x00) is not allowed in SQL query")
        if max_rows is not None and max_rows < 1:
            raise ValueError("max_rows must be >= 1")
        sock = self._require_sock()
        _send_frontend_msg(sock, b"Q", sql.encode("utf-8") + b"\x00")

        last_tag: str | None = None
        last_rows: list[dict] = []
        current_cols: list[tuple[str, int, int]] | None = None
        current_rows: list[dict] = []
        pending_error: PgError | None = None
        row_limit_exceeded = False

        while True:
            msg_type, payload = _read_backend_msg(sock)
            if msg_type == b"T":
                current_cols = _parse_row_description(payload)
                current_rows = []
                last_rows = current_rows
            elif msg_type == b"D":
                if current_cols is None:
                    raise PgError(code="08P01", message="Received DataRow without RowDescription")
                if max_rows is not None and len(current_rows) >= max_rows:
                    row_limit_exceeded = True
                elif not row_limit_exceeded:
                    current_rows.append(_decode_data_row(payload, current_cols))
                    last_rows = current_rows
            elif msg_type == b"C":
                tag = payload.rstrip(b"\x00").decode("utf-8", errors="replace")
                if tag:
                    last_tag = tag
                current_cols = None
            elif msg_type == b"I":
                current_cols = None
            elif msg_type == b"S":
                self._record_parameter_status(payload)
            elif msg_type == b"N":
                continue
            elif msg_type == b"E":
                err = _parse_error_response(payload)
                if pending_error is None:
                    pending_error = err
            elif msg_type == b"Z":
                break

        if pending_error is not None:
            raise pending_error
        if row_limit_exceeded:
            raise ValueError("Result row limit exceeded")
        return last_tag, last_rows

    def query(self, sql: str, *, max_rows: int | None = None) -> list[dict]:
        """Execute SQL via Simple Query protocol and return decoded rows."""
        _, rows = self.execute(sql, max_rows=max_rows)
        return rows

    def cancel(self) -> None:
        """Send an out-of-band PostgreSQL CancelRequest on a short-lived socket."""
        if self.backend_pid is None or self.secret_key is None:
            raise PgError(code="08003", message="Cannot cancel query without BackendKeyData")
        cancel_sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        try:
            packet = struct.pack(
                "!IIII", 16, _PG_CANCEL_REQUEST_CODE, self.backend_pid, self.secret_key
            )
            cancel_sock.sendall(packet)
        finally:
            cancel_sock.close()

    def close(self) -> None:
        """Send Terminate ('X') if open and close the underlying TCP socket."""
        sock = self._sock
        if sock is None:
            return
        self._sock = None
        try:
            sock.sendall(b"X" + struct.pack("!I", 4))
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self) -> PgWireConnection:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()
