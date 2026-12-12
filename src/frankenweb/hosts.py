"""One spelling per host, for every rule that keys on a host.

The pacer's queues, the cache key and keep times, and a session's domains must all
see the same name for the same server. Otherwise `www.example.com.` (an absolute DNS
name), `WWW.EXAMPLE.COM`, `www.example。com` (an ideographic full stop) and the
Unicode and punycode spellings of one name would each get a queue or entry of their
own, and a pacing rule would miss them.
"""

import ipaddress
import re
import socket
from urllib.parse import unquote, urlsplit

import idna

# Dots that IDNA (UTS 46) reads as a label separator.
_DOTS = str.maketrans({"。": ".", "．": ".", "｡": "."})

DEFAULT_PORTS = {"http": 80, "https": 443}


def canonical_host(host: str) -> str:
    """Lower case, the dot forms made ".", trailing dots gone, IDNA (UTS 46) A-labels.

    A host IDNA refuses (an underscore, a glob) keeps the rest of the cleaning.
    IPv4 aliases and IPv6 literals use their canonical numeric spelling.
    """
    if "%" in host and ":" not in host:
        # curl decodes host escapes before resolving. Only accept a decoded DNS
        # name here, never a new authority delimiter or another layer of escapes.
        decoded = unquote(host)
        if all(c.isalnum() or c in ".-_。．｡" for c in decoded):
            host = decoded
    h = host.strip().translate(_DOTS).lower().rstrip(".")
    if ":" in h:
        try:
            return str(ipaddress.IPv6Address(h))
        except ValueError:
            return h
    try:
        h = idna.encode(h, uts46=True).decode("ascii")
    except idna.IDNAError, UnicodeError:
        pass
    # curl accepts the traditional one to four part IPv4 syntax, including
    # octal and hex. inet_aton parses it locally without a DNS lookup.
    if re.fullmatch(r"[0-9][0-9a-fx.]*", h):
        try:
            return socket.inet_ntoa(socket.inet_aton(h))
        except OSError:
            pass
    return h


def url_host(url: str) -> str:
    """The canonical host of a URL; "" when it has none or cannot be parsed."""
    try:
        return canonical_host(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def canonical_netloc(scheme: str, netloc: str) -> str:
    """netloc with the host made canonical and the scheme's default port dropped.
    The user part stays as it is."""
    userinfo, sep, hostport = netloc.rpartition("@")
    if hostport.startswith("["):  # [v6]:port
        end = hostport.find("]")
        host, rest = hostport[1:end], hostport[end + 1 :]
        port = rest[1:] if rest.startswith(":") else ""
    else:
        host, _, port = hostport.partition(":")
    host = canonical_host(host)
    if ":" in host:
        host = f"[{host}]"
    if port and port.isdigit() and int(port) == DEFAULT_PORTS.get(scheme.lower()):
        port = ""
    return f"{userinfo}{sep}{host}{':' + port if port else ''}"
