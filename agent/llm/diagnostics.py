"""Safe failure labels for the live adapter. Never serialize provider error text."""
import http.client
import socket
import ssl
import urllib.error


def failure_category(error, phase):
    cause = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(cause, socket.gaierror):
        return "dns"
    if isinstance(cause, ssl.SSLCertVerificationError):
        return "certificate"
    if isinstance(cause, ssl.SSLError):
        return "tls"
    if isinstance(cause, TimeoutError):
        return "read_timeout" if phase == "read" else "open_timeout"
    if isinstance(cause, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(cause, ConnectionResetError):
        return "connection_reset"
    if isinstance(cause, http.client.IncompleteRead):
        return "incomplete_read"
    if phase == "decode":
        return "response_format"
    if isinstance(cause, OSError):
        return "network_io"
    return "unclassified"
