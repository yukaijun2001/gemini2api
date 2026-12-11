"""Normalize common proxy export formats into a curl-compatible URL.

Supported examples:
  http://user:pass@host:8080
  https://host:8080/
  socks5://user:pass@host:1080
  socks5h://host:1080
  socks://host:1080          (alias for socks5)
  host:8080
  user:pass@host:8080
  host:8080:user:pass
  user:pass:host:8080
  host:8080@user:pass
  [2001:db8::1]:8080
  [2001:db8::1]:8080:user:pass
  user:pass@[2001:db8::1]:8080

The stored value always has a scheme (default ``http``). Credentials are
percent-encoded in the URL and split out again for curl_cffi's ``proxy_auth``.
"""

from urllib.parse import quote, unquote, urlsplit, urlunsplit


PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})
SCHEME_ALIASES = {"socks": "socks5"}
DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
    "socks4": 1080,
    "socks4a": 1080,
    "socks5": 1080,
    "socks5h": 1080,
}
# Ports commonly used by HTTP/SOCKS proxy providers.  Only used to resolve an
# ambiguous ``a:b:c:d`` input, never to reject anything.
COMMON_PROXY_PORTS = frozenset({
    80, 443, 1080, 1081, 1088, 3128, 4145, 8000, 8001, 8008, 8080, 8081,
    8085, 8888, 9000, 9050, 10000, 10808, 10809, 10810, 18080, 28080, 31280,
})


def _clean_text(raw: str | None) -> str:
    text = (raw or "").strip()
    # Users often paste a quoted value copied from a provider dashboard.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    return text


def _validate_host(host: str) -> str:
    if not host:
        raise ValueError("proxy host is required")
    if any(ch.isspace() for ch in host) or "/" in host or "@" in host:
        raise ValueError("invalid proxy host")
    return host


def _validate_port(port: int | str) -> int:
    if isinstance(port, str):
        if not port.isdigit():
            raise ValueError("invalid proxy port")
        port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("proxy port must be between 1 and 65535")
    return port


def _split_host_port(value: str) -> tuple[str, int]:
    value = value.strip()
    if not value:
        raise ValueError("proxy host is required")
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            raise ValueError("invalid IPv6 proxy host")
        host = value[1:end]
        rest = value[end + 1:]
        if not rest.startswith(":"):
            raise ValueError("proxy port is required")
        port_text = rest[1:]
    else:
        if value.count(":") != 1:
            raise ValueError("proxy must contain host:port")
        host, port_text = value.rsplit(":", 1)
    _validate_host(host)
    port = _validate_port(port_text)
    return host, port


def _strip_endpoint_path(value: str) -> str:
    """Drop a trailing URL path/query/fragment from a bare host:port value."""
    value = value.strip()
    if not value:
        return value
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return value
        tail = value[end + 1:]
        for sep in ("/", "?", "#"):
            idx = tail.find(sep)
            if idx != -1:
                tail = tail[:idx]
        return value[:end + 1] + tail
    if value.count(":") == 1:
        for sep in ("/", "?", "#"):
            idx = value.find(sep)
            if idx != -1:
                value = value[:idx]
    return value


def _try_host_port(value: str) -> tuple[str, int] | None:
    try:
        return _split_host_port(_strip_endpoint_path(value))
    except ValueError:
        return None


def _split_userinfo(value: str) -> tuple[str, str]:
    value = value.strip()
    if not value:
        raise ValueError("proxy username is required")
    if ":" in value:
        user, password = value.split(":", 1)
    else:
        user, password = value, ""
    user = unquote(user)
    password = unquote(password)
    if not user:
        raise ValueError("proxy username is required")
    return user, password


def _endpoint_score(endpoint: tuple[str, int]) -> int:
    host, port = endpoint
    score = 0
    if host.lower() == "localhost" or "." in host or ":" in host:
        score += 4
    if port in COMMON_PROXY_PORTS:
        score += 2
    elif port < 1024:
        score += 1
    return score


def _build(scheme: str, host: str, port: int, user: str = "", password: str = "") -> str:
    host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if user:
        auth = quote(user, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        return f"{scheme}://{auth}@{host_part}:{port}"
    return f"{scheme}://{host_part}:{port}"


def _parse_at_form(text: str) -> tuple[str, int, str, str] | None:
    """Parse both ``user:pass@host:port`` and ``host:port@user:pass``."""
    candidates: list[tuple[int, tuple[str, int], str]] = []
    for idx, ch in enumerate(text):
        if ch != "@":
            continue
        left, right = text[:idx], text[idx + 1:]
        left_hp = _try_host_port(left)
        right_hp = _try_host_port(right)
        if left_hp is not None:
            candidates.append((_endpoint_score(left_hp), left_hp, right))
        if right_hp is not None:
            candidates.append((_endpoint_score(right_hp), right_hp, left))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    best_score = candidates[0][0]
    best = [item for item in candidates if item[0] == best_score]
    if len({(hp, userinfo) for _, hp, userinfo in best}) > 1:
        raise ValueError("ambiguous proxy format")
    _, (host, port), userinfo = best[0]
    user, password = _split_userinfo(userinfo)
    return host, port, user, password


def _host_first_candidate(parts: list[str]) -> tuple[str, int, str, str] | None:
    endpoint = _try_host_port(f"{parts[0]}:{parts[1]}")
    if endpoint is None:
        return None
    user = unquote(parts[2])
    password = unquote(":".join(parts[3:]))
    if not user:
        raise ValueError("proxy username is required")
    return endpoint[0], endpoint[1], user, password


def _user_first_candidate(parts: list[str]) -> tuple[str, int, str, str] | None:
    """Parse ``user:pass:host:port``; a password may itself contain ``:``."""
    for idx in range(len(parts) - 2, 1, -1):
        if idx + 2 != len(parts):
            continue
        endpoint = _try_host_port(f"{parts[idx]}:{parts[idx + 1]}")
        if endpoint is None:
            continue
        user = unquote(parts[0])
        password = unquote(":".join(parts[1:idx]))
        if not user:
            raise ValueError("proxy username is required")
        return endpoint[0], endpoint[1], user, password
    return None


def _parse_colon_fields(value: str) -> tuple[str, int, str, str] | None:
    text = value.strip()
    if not text:
        return None
    # [2001:db8::1]:8080[:user:pass]
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return None
        host_part = text[:end + 1]
        rest = text[end + 1:]
        if not rest.startswith(":"):
            return None
        port_text, sep, auth = rest[1:].partition(":")
        if not port_text:
            return None
        try:
            host, port = _split_host_port(f"{host_part}:{port_text}")
        except ValueError:
            return None
        if not sep:
            return host, port, "", ""
        user, password = _split_userinfo(auth)
        return host, port, user, password

    parts = text.split(":")
    if len(parts) == 3:
        # host:port:user (empty password)
        endpoint = _try_host_port(f"{parts[0]}:{parts[1]}")
        if endpoint is not None and parts[2]:
            user = unquote(parts[2])
            if user:
                return endpoint[0], endpoint[1], user, ""
        return None
    if len(parts) < 4:
        return None
    host_first = _host_first_candidate(parts)
    user_first = _user_first_candidate(parts)
    if host_first is None and user_first is None:
        return None
    if host_first is None:
        return user_first
    if user_first is None:
        return host_first
    host_score = _endpoint_score((host_first[0], host_first[1]))
    user_score = _endpoint_score((user_first[0], user_first[1]))
    if host_score > user_score:
        return host_first
    if user_score > host_score:
        return user_first
    raise ValueError("ambiguous proxy format")


def _parse_bare_components(text: str) -> tuple[str, int, str, str]:
    text = text.strip()
    if not text:
        raise ValueError("proxy host is required")
    at_parsed = _parse_at_form(text)
    if at_parsed is not None:
        return at_parsed
    endpoint = _try_host_port(text)
    if endpoint is not None:
        return endpoint[0], endpoint[1], "", ""
    colon_parsed = _parse_colon_fields(text)
    if colon_parsed is not None:
        return colon_parsed
    raise ValueError("invalid proxy; use host:port or a proxy URL")


def _parse_url_components(scheme: str, rest: str) -> tuple[str, int, str, str]:
    if "://" in rest:
        raise ValueError("invalid proxy URL")
    try:
        parts = urlsplit(f"{scheme}://{rest}")
        host = parts.hostname
        port = parts.port
    except ValueError as e:
        raise ValueError("invalid proxy URL") from e
    if not host:
        raise ValueError("proxy host is required")
    _validate_host(host)
    if port is None:
        port = DEFAULT_PORTS[scheme]
    else:
        port = _validate_port(port)
    user = unquote(parts.username or "")
    password = unquote(parts.password or "")
    if password and not user:
        raise ValueError("proxy username is required")
    return host, port, user, password


def normalize_proxy(raw: str | None) -> str:
    """Return a normalized proxy URL, or ``""`` when no proxy was supplied."""
    text = _clean_text(raw)
    if not text:
        return ""

    if "://" in text:
        scheme_text, rest = text.split("://", 1)
        scheme = SCHEME_ALIASES.get(scheme_text.strip().lower(), scheme_text.strip().lower())
        if scheme not in PROXY_SCHEMES:
            raise ValueError(f"unsupported proxy scheme: {scheme}")
        rest = rest.strip()
        if not rest:
            raise ValueError("proxy host is required")
        try:
            host, port, user, password = _parse_url_components(scheme, rest)
        except ValueError as url_error:
            # Some providers export ``scheme://host:port:user:pass``.  Try the
            # bare parser before rejecting it.
            try:
                host, port, user, password = _parse_bare_components(rest)
            except ValueError:
                raise url_error from None
        return _build(scheme, host, port, user, password)

    host, port, user, password = _parse_bare_components(text)
    return _build("http", host, port, user, password)


def split_proxy_auth(proxy: str | None) -> tuple[str, tuple[str, str] | None]:
    """Split a normalized proxy URL into a credential-free URL and ``proxy_auth``."""
    text = _clean_text(proxy)
    if not text:
        return "", None
    try:
        parts = urlsplit(text)
        if parts.username is None and parts.password is None:
            return text, None
        user = unquote(parts.username or "")
        password = unquote(parts.password or "")
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port else ""
        clean = urlunsplit((parts.scheme, f"{host}{port}", "", "", ""))
        return clean, (user, password)
    except (TypeError, ValueError):
        return text, None


def mask_proxy(proxy: str | None) -> str:
    """Mask the password for panel display; never expose proxy credentials."""
    text = _clean_text(proxy)
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        if parts.password is None:
            return text
        user = quote(unquote(parts.username or ""), safe="")
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port else ""
        auth = f"{user}:***@" if user else "***@"
        return urlunsplit((parts.scheme, f"{auth}{host}{port}", "", "", ""))
    except (TypeError, ValueError):
        return text
