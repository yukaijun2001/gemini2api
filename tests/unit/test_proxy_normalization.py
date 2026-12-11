"""账号「代理出口」规范化：兼容常见代理导出格式。

用户会从各种代理服务商面板复制不同格式，这里钉死：
- URL 形式（http/https/socks4/socks4a/socks5/socks5h，可带尾随 /、查询串）；
- 无 scheme 的 host:port、user:pass@host:port、host:port:user:pass、
  user:pass:host:port、host:port@user:pass；
- IPv6 方括号形式；
- 凭据里的特殊字符（@、:、%XX）只编码一次，split_proxy_auth 能还原；
- 非法输入抛 ValueError，由 admin 接口转成 400。
"""

import pytest

from app.utils.proxy import mask_proxy, normalize_proxy, split_proxy_auth


@pytest.mark.parametrize("raw,expected", [
    # URL forms
    ("http://user:pass@host:8080", "http://user:pass@host:8080"),
    ("http://user:pass@host:8080/", "http://user:pass@host:8080"),
    ("https://host:8080/", "https://host:8080"),
    ("socks5://user:pass@host:1080", "socks5://user:pass@host:1080"),
    ("socks5h://host:1080", "socks5h://host:1080"),
    ("socks4://host:1080", "socks4://host:1080"),
    ("socks4a://host:1080", "socks4a://host:1080"),
    ("socks://host:1080", "socks5://host:1080"),
    ("HTTP://USER:PASS@HOST:8080", "http://USER:PASS@host:8080"),
    ("http://host", "http://host:80"),
    ("https://host", "https://host:443"),
    ("socks5://host", "socks5://host:1080"),
    ("http://user:pass@host:8080/path?x=1#frag", "http://user:pass@host:8080"),
    # scheme-less forms
    ("host:8080", "http://host:8080"),
    ("host:8080/", "http://host:8080"),
    ("user:pass@host:8080", "http://user:pass@host:8080"),
    ("host:8080:user:pass", "http://user:pass@host:8080"),
    ("host:8080:user", "http://user@host:8080"),
    ("host:8080:user:", "http://user@host:8080"),
    ("user:pass:host:8080", "http://user:pass@host:8080"),
    ("host:8080@user:pass", "http://user:pass@host:8080"),
    # password / username may contain colons
    ("host:8080:user:pa:ss", "http://user:pa%3Ass@host:8080"),
    ("user:pa:ss:host:8080", "http://user:pa%3Ass@host:8080"),
    # IPv6
    ("[2001:db8::1]:8080", "http://[2001:db8::1]:8080"),
    ("[2001:db8::1]:8080:user:pass", "http://user:pass@[2001:db8::1]:8080"),
    ("user:pass@[2001:db8::1]:8080", "http://user:pass@[2001:db8::1]:8080"),
    ("http://[2001:db8::1]:8080/", "http://[2001:db8::1]:8080"),
    # percent-encoded credentials are decoded and encoded exactly once
    ("http://user%40name:p%40ss@host:8080", "http://user%40name:p%40ss@host:8080"),
    ("user%40name:p%40ss@host:8080", "http://user%40name:p%40ss@host:8080"),
    # unencoded @ in a password
    ("user:p@ss@host:8080", "http://user:p%40ss@host:8080"),
    # quoted paste
    ("  'http://user:pass@host:8080/'  ", "http://user:pass@host:8080"),
    # scheme + provider-specific host:port:user:pass
    ("http://host:8080:user:pass", "http://user:pass@host:8080"),
    ("http://user:pass:host:8080", "http://user:pass@host:8080"),
    ("http://host:8080@user:pass", "http://user:pass@host:8080"),
    # numeric credentials that could look like host:port
    ("12345:67890:proxy:8080", "http://12345:67890@proxy:8080"),
    ("1.2.3.4:8080:user:pass", "http://user:pass@1.2.3.4:8080"),
    ("user:pass:1.2.3.4:8080", "http://user:pass@1.2.3.4:8080"),
])
def test_normalize_common_formats(raw, expected):
    assert normalize_proxy(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_blank_means_no_proxy(raw):
    assert normalize_proxy(raw) == ""


@pytest.mark.parametrize("raw", [
    "ftp://host:8080",
    "host",
    "host:99999",
    "host:abc",
    "http://",
    "user:pass@host",
    "user:pass:host:8080:extra",
    "http://bad host:8080",
    "http://[::1",
])
def test_invalid_proxy_is_rejected(raw):
    with pytest.raises(ValueError):
        normalize_proxy(raw)


def test_split_proxy_auth_removes_credentials_from_the_url():
    url, auth = split_proxy_auth("http://user:p%40ss@host:8080")
    assert url == "http://host:8080"
    assert auth == ("user", "p@ss")


def test_split_proxy_auth_handles_ipv6_and_socks():
    url, auth = split_proxy_auth("socks5h://user:pass@[2001:db8::1]:1080")
    assert url == "socks5h://[2001:db8::1]:1080"
    assert auth == ("user", "pass")


def test_split_proxy_auth_without_credentials():
    assert split_proxy_auth("http://host:8080") == ("http://host:8080", None)
    assert split_proxy_auth("") == ("", None)


def test_split_proxy_auth_user_without_password():
    url, auth = split_proxy_auth("http://user@host:8080")
    assert url == "http://host:8080"
    assert auth == ("user", "")


def test_mask_proxy_never_exposes_the_password():
    assert mask_proxy("http://user:pass@host:8080") == "http://user:***@host:8080"
    assert mask_proxy("http://user:p%40ss@host:8080") == "http://user:***@host:8080"
    assert mask_proxy("socks5h://user:pass@[2001:db8::1]:1080") == \
        "socks5h://user:***@[2001:db8::1]:1080"
    assert mask_proxy("http://host:8080") == "http://host:8080"
    assert mask_proxy("") == ""
