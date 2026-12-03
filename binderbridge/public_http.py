"""HTTP transport for fetching URLs supplied by members."""

import ipaddress
import socket
from http.client import HTTPConnection, HTTPSConnection
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, build_opener


IPV6_TRANSLATION_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _is_public_address(address):
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif (
            address.is_site_local
            or address.sixtofour
            or address.teredo
            or any(address in network for network in IPV6_TRANSLATION_NETWORKS)
        ):
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def _public_stream_addresses(host, port):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or any(
        not _is_public_address(ipaddress.ip_address(sockaddr[0].split("%", 1)[0]))
        for _, _, _, _, sockaddr in addresses
    ):
        raise ValueError("Outbound HTTP requests require a public destination.")
    return addresses


def public_http_host_is_blocked(host, resolve=False):
    host = str(host or "").strip().strip("[]").lower()
    if not host or host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        if not resolve:
            return False
        try:
            _public_stream_addresses(host, None)
        except ValueError:
            return True
        except OSError as exc:
            raise ValueError("Destination host could not be resolved.") from exc
        return False
    return not _is_public_address(address)


def _connect_to_public_address(address, timeout, source_address):
    host, port = address
    error = OSError("Could not connect to the destination.")
    for family, socktype, proto, _, sockaddr in _public_stream_addresses(host, port):
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            error = exc
            if sock is not None:
                sock.close()
    raise error


class _PublicHTTPConnection(HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_to_public_address


class _PublicHTTPSConnection(HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # HTTPSConnection still uses the original hostname for SNI and certificate verification.
        self._create_connection = _connect_to_public_address


class _PublicHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req)


def build_public_http_opener(redirect_handler):
    # A separate proxy could resolve the hostname independently of the address check.
    return build_opener(ProxyHandler({}), _PublicHTTPHandler(), _PublicHTTPSHandler(), redirect_handler)
