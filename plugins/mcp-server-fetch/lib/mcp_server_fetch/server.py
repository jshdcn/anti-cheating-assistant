"""MCP fetch server implemented with Python stdlib and the system curl binary.

The protocol layer is local to the plugin; network I/O goes through ``curl``
instead of a Python HTTP client, and HTML conversion uses only the standard
library. No PyPI packages are required at runtime.
"""

from __future__ import annotations

import argparse
import codecs
import copy
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, urlunparse

from .html_markdown import extract_content_from_html
from .protocol import MCPServer, ToolError, ToolResult
from .robots import RobotsRules

DEFAULT_TIMEOUT_MS = 30_000
MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 600_000
TIMEOUT_ENV = "FETCH_TIMEOUT_MS"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
DEFAULT_USER_AGENT_AUTONOMOUS = (
    "ModelContextProtocol/1.0 (Autonomous; +https://github.com/modelcontextprotocol/servers)"
)
DEFAULT_USER_AGENT_MANUAL = (
    "ModelContextProtocol/1.0 (User-Specified; +https://github.com/modelcontextprotocol/servers)"
)
MARKDOWN_ACCEPT = "text/markdown, text/html;q=0.9, */*;q=0.8"
REDIRECT_STATUSES = {301, 302, 303, 307, 308}

_NON_PUBLIC_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "240.0.0.0/4",
        "::/96",
        "64:ff9b:1::/48",
        "100::/64",
        "2001::/23",
        "2001:db8::/32",
        "2002::/16",
        "3fff::/20",
        "fc00::/7",
        "fe80::/10",
        "fec0::/10",
    )
)
_PUBLIC_EXCEPTIONS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "192.0.0.9/32",
        "192.0.0.10/32",
        "2001:1::1/128",
        "2001:1::2/128",
        "2001:3::/32",
        "2001:4:112::/48",
        "2001:20::/28",
        "2001:30::/28",
    )
)
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")
_IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
_NOT_WEB_TEXT_CODECS = ("idna", "punycode", "unicode-escape", "raw-unicode-escape")


def _is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    elif isinstance(ip, ipaddress.IPv6Address) and (
        ip in _NAT64_WELL_KNOWN or ip in _IPV4_TRANSLATED
    ):
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if any(ip in network for network in _PUBLIC_EXCEPTIONS):
        return True
    if any(ip in network for network in _NON_PUBLIC_NETWORKS):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip not in _IPV6_GLOBAL_UNICAST:
        return False
    return ip.is_global and not ip.is_multicast


def _ascii_host(host: str) -> str:
    host = host.strip().strip("[]")
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return host.lower()


def _resolve_host(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in seen:
            seen.append(address)
    return seen


def _normalize_allowed_host(entry: str) -> str:
    value = entry.strip().rstrip(".").lower()
    wildcard = value.startswith("*.")
    name = value[2:] if wildcard else value
    if not wildcard:
        try:
            return ipaddress.ip_address(name.strip("[]")).compressed
        except ValueError:
            pass
    if not name or any(c in name for c in "*/\\:@[]?#% ") or ".." in name:
        raise ValueError(f"{entry!r} is not a host name, an IP address or *.<domain>")
    ascii_name = _ascii_host(name)
    if wildcard:
        last = ascii_name.rsplit(".", 1)[-1]
        if last.isdigit() or (last.startswith("0x") and all(c in "0123456789abcdef" for c in last[2:])):
            raise ValueError(f"{entry!r} puts a wildcard on an IP address")
        return "*." + ascii_name
    return ascii_name


def _host_is_allowed(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    if not allowed_hosts:
        return True
    host = _ascii_host(host)
    try:
        host_ip = ipaddress.ip_address(host).compressed
        is_ip = True
    except ValueError:
        host_ip = host
        is_ip = False
    for entry in allowed_hosts:
        if entry.startswith("*."):
            if not is_ip and host.endswith(entry[1:]):
                return True
        elif host_ip == entry or host == entry:
            return True
    return False


class FetchConfig:
    def __init__(
        self,
        user_agent: str | None = None,
        ignore_robots_txt: bool = False,
        proxy_url: str | None = None,
        allow_private_ips: bool = False,
        allowed_hosts: tuple[str, ...] = (),
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ):
        self.user_agent = user_agent or DEFAULT_USER_AGENT_AUTONOMOUS
        self.ignore_robots_txt = ignore_robots_txt
        self.proxy_url = proxy_url
        self.allow_private_ips = allow_private_ips
        self.allowed_hosts = allowed_hosts
        self.timeout_ms = timeout_ms


def _parse_int(value, name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ToolError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ToolError(f"{name} must be <= {maximum}")
    return value


def _parse_bool(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ToolError(f"{name} must be a boolean")
    return value


def _parse_str(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{name} must be a non-empty string")
    return value.strip()


def _validate_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ToolError(f"Invalid URL (only absolute http/https URLs are supported): {url}")
    return url


def _port_for(parsed) -> int:
    if parsed.port:
        return parsed.port
    return 443 if parsed.scheme == "https" else 80


def _check_destination(url: str, config: FetchConfig) -> tuple[str, int]:
    _validate_url(url)
    parsed = urlparse(url)
    host = _ascii_host(parsed.hostname or "")
    if not host:
        raise ToolError(f"Invalid URL (missing hostname): {url}")
    if not _host_is_allowed(host, config.allowed_hosts):
        raise ToolError(f"Refused to fetch {url}: host '{host}' is not in --allowed-hosts")
    port = _port_for(parsed)
    try:
        addresses = _resolve_host(host, port)
    except socket.gaierror:
        addresses = []
    if not config.allow_private_ips:
        for address in addresses:
            if not _is_public_address(address):
                raise ToolError(
                    f"Refused to fetch {url}: {host} resolves to {address}, "
                    "which is not a public address. Start the server with "
                    "--allow-private-ips to allow private, loopback and link-local addresses."
                )
    return host, port


def _proxy_configured(config: FetchConfig) -> bool:
    if config.proxy_url:
        return True
    return any(os.environ.get(name) for name in (
        "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
        "ALL_PROXY", "all_proxy",
    ))


def _decode_bytes(data: bytes, encoding: str | None) -> str:
    if encoding:
        try:
            name = codecs.lookup(encoding).name
        except LookupError:
            encoding = None
        else:
            if name in _NOT_WEB_TEXT_CODECS:
                encoding = None
    if not encoding:
        encoding = "utf-8"
    return data.decode(encoding, errors="replace")


def _decode_page(content_type: str, content: bytes) -> str:
    charset = None
    match = re.search(r"charset\s*=\s*['\"]?([^\s;'\"]+)", content_type, re.I)
    if match:
        charset = match.group(1).strip()
    media_type = content_type.split(";", 1)[0].strip().lower()
    if charset is None and media_type in ("", "text/html", "application/xhtml+xml"):
        if content.startswith(codecs.BOM_UTF8):
            return content[len(codecs.BOM_UTF8):].decode("utf-8", errors="replace")
        if content.startswith(codecs.BOM_UTF16_LE):
            return content[len(codecs.BOM_UTF16_LE):].decode("utf-16-le", errors="replace")
        if content.startswith(codecs.BOM_UTF16_BE):
            return content[len(codecs.BOM_UTF16_BE):].decode("utf-16-be", errors="replace")
        head = content[:1024].decode("ascii", errors="ignore")
        try:
            builder = _MetaCharsetSniffer()
            builder.feed(head)
            declared = builder.declared
        except Exception:
            declared = None
        if declared:
            try:
                codec_name = codecs.lookup(declared).name
            except LookupError:
                codec_name = None
            if codec_name and codec_name not in _NOT_WEB_TEXT_CODECS:
                charset = declared
    return _decode_bytes(content, charset)


class _MetaCharsetSniffer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.declared: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "meta" or self.declared:
            return
        values = {name.lower(): (value or "").strip() for name, value in attrs}
        if values.get("charset"):
            self.declared = values["charset"]
        elif values.get("http-equiv", "").lower() == "content-type":
            match = re.search(r"charset\s*=\s*[\"']?\s*([^\s\"';]+)", values.get("content", ""), re.I)
            if match:
                self.declared = match.group(1)


class _CurlResponse:
    def __init__(self, status: int, content_type: str, body: bytes, redirect_url: str, final_url: str):
        self.status = status
        self.content_type = content_type
        self.body = body
        self.redirect_url = redirect_url
        self.final_url = final_url


def _curl_request(
    url: str,
    config: FetchConfig,
    timeout_ms: int,
    *,
    accept: str | None,
    pinned_ip: str | None,
) -> _CurlResponse:
    timeout_s = max(0.1, timeout_ms / 1000.0)
    with tempfile.TemporaryDirectory(prefix="nopass-fetch-") as tmp:
        body_path = os.path.join(tmp, "body")
        header_path = os.path.join(tmp, "headers")
        cmd = [
            "curl",
            "-sS",
            "--proto", "=http,https",
            "--connect-timeout", f"{min(timeout_s, 30.0):.3f}",
            "--max-time", f"{timeout_s:.3f}",
            "--max-filesize", str(MAX_RESPONSE_BYTES),
            "-A", config.user_agent,
            "-D", header_path,
            "-o", body_path,
            "--write-out", "%{http_code}\n%{content_type}\n%{redirect_url}\n%{url_effective}",
        ]
        if accept:
            cmd.extend(["-H", f"Accept: {accept}"])
        if config.proxy_url:
            cmd.extend(["--proxy", config.proxy_url])
        if pinned_ip and not _proxy_configured(config):
            host = _ascii_host(urlparse(url).hostname or "")
            port = _port_for(urlparse(url))
            address = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
            cmd.extend(["--resolve", f"{host}:{port}:{address}"])
        cmd.append(url)
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_s + 5,
                check=False,
            )
        except FileNotFoundError:
            raise ToolError("Failed to run curl: curl is not installed")
        except subprocess.TimeoutExpired:
            raise ToolError(f"Failed to fetch {url}: timed out after {timeout_ms} ms")
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            if proc.returncode == 28:
                raise ToolError(f"Failed to fetch {url}: timed out after {timeout_ms} ms")
            if proc.returncode == 63:
                raise ToolError(
                    f"Failed to fetch {url}: the response body is larger than the "
                    f"{MAX_RESPONSE_BYTES} byte limit this server reads"
                )
            raise ToolError(f"Failed to fetch {url}: curl exited {proc.returncode}: {stderr[-500:]}")
        meta = proc.stdout.decode("utf-8", errors="replace").splitlines()
        status_code = 0
        content_type = ""
        redirect_url = ""
        final_url = url
        if meta:
            try:
                status_code = int(meta[0].strip() or "0")
            except ValueError:
                status_code = 0
        if len(meta) > 1:
            content_type = meta[1].strip()
        if len(meta) > 2:
            redirect_url = meta[2].strip()
        if len(meta) > 3:
            final_url = meta[3].strip() or url
        if not redirect_url:
            try:
                with open(header_path, "r", encoding="iso-8859-1", errors="replace") as fh:
                    for line in fh:
                        if line.lower().startswith("location:"):
                            redirect_url = line.split(":", 1)[1].strip()
                            break
            except OSError:
                pass
        if not content_type:
            try:
                with open(header_path, "r", encoding="iso-8859-1", errors="replace") as fh:
                    for line in fh:
                        if line.lower().startswith("content-type:"):
                            content_type = line.split(":", 1)[1].strip()
                            break
            except OSError:
                pass
        try:
            with open(body_path, "rb") as fh:
                body = fh.read(MAX_RESPONSE_BYTES + 1)
        except OSError:
            body = b""
        if len(body) > MAX_RESPONSE_BYTES:
            raise ToolError(
                f"Failed to fetch {url}: the response body is larger than the "
                f"{MAX_RESPONSE_BYTES} byte limit this server reads"
            )
        return _CurlResponse(status_code, content_type, body, redirect_url, final_url)


def _http_get_follow(
    url: str,
    config: FetchConfig,
    timeout_ms: int,
    *,
    accept: str | None,
    check_robots: bool,
    max_redirects: int = MAX_REDIRECTS,
) -> _CurlResponse:
    current = url
    for hop in range(max_redirects + 1):
        host, port = _check_destination(current, config)
        addresses = []
        try:
            addresses = _resolve_host(host, port)
        except socket.gaierror:
            pass
        public_addresses = [addr for addr in addresses if config.allow_private_ips or _is_public_address(addr)]
        pinned = public_addresses[0] if public_addresses else None
        response = _curl_request(
            current, config, timeout_ms, accept=accept, pinned_ip=pinned
        )
        if response.status in REDIRECT_STATUSES:
            location = response.redirect_url
            if not location:
                raise ToolError(f"Failed to fetch {current}: redirect without a Location header")
            next_url = urljoin(current, location)
            if hop >= max_redirects:
                raise ToolError("Exceeded maximum allowed redirects.")
            if check_robots and not config.ignore_robots_txt:
                _check_may_autonomously_fetch_url(
                    next_url, config, timeout_ms=timeout_ms
                )
            current = next_url
            continue
        response.final_url = current
        return response
    raise ToolError("Exceeded maximum allowed redirects.")


def _robots_txt_url(url: str) -> str:
    parsed = urlparse(url)
    return urlunparse((parsed.scheme, parsed.netloc, "/robots.txt", "", "", ""))


def _check_may_autonomously_fetch_url(
    url: str, config: FetchConfig, timeout_ms: int = DEFAULT_TIMEOUT_MS
) -> None:
    robots_url = _robots_txt_url(url)
    try:
        response = _http_get_follow(
            robots_url,
            config,
            timeout_ms,
            accept=None,
            check_robots=False,
            max_redirects=MAX_REDIRECTS,
        )
    except ToolError as exc:
        msg = str(exc)
        if "Failed to fetch" in msg:
            raise ToolError(
                f"Failed to fetch robots.txt {robots_url} due to a connection issue: {msg}"
            ) from None
        raise
    if response.status in (401, 403) or response.status >= 500:
        raise ToolError(
            f"When fetching robots.txt ({robots_url}), received status {response.status} "
            "so assuming that autonomous fetching is not allowed, the user can try "
            "manually fetching by using the fetch prompt"
        )
    if 400 <= response.status < 500:
        return
    if response.status < 200 or response.status >= 300:
        return
    robot_txt = _decode_page(response.content_type, response.body).lstrip("\ufeff")
    try:
        parser = RobotsRules.parse(robot_txt)
    except ValueError:
        raise ToolError(
            f"The sites robots.txt ({robots_url}) is too complex to evaluate, so "
            "assuming that autonomous fetching is not allowed, the user can try "
            "manually fetching by using the fetch prompt"
        ) from None
    spellings = _path_spellings(url)
    if not all(parser.can_fetch(spelling, config.user_agent) for spelling in spellings):
        raise ToolError(
            f"The sites robots.txt ({robots_url}), specifies that autonomous fetching "
            f"of this page is not allowed, <useragent>{config.user_agent}</useragent>\n"
            f"<url>{url}</url>\n<robots>\n{robot_txt}\n</robots>\n"
            "The assistant must let the user know that it failed to view the page."
        )


def _resolve_path_url(url: str, *, backslash_separator: bool = False, drop_parameters: bool = False) -> str:
    parsed = urlparse(url)
    path = parsed.path
    if backslash_separator:
        path = path.replace("\\", "/")
    if drop_parameters:
        query = ""
    else:
        query = parsed.query
    # Normalize dot segments as a browser/git-style resolver would.
    leading = "/" if path.startswith("/") else ""
    parts: list[str] = []
    for part in path.split("/"):
        if part == ".":
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            continue
        parts.append(part)
    normalized = leading + "/".join(parts)
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    return urlunparse((parsed.scheme, parsed.netloc, normalized, "", query, ""))


def _path_spellings(url: str) -> tuple[str, ...]:
    return (
        url,
        _resolve_path_url(url),
        _resolve_path_url(url, backslash_separator=True),
        _resolve_path_url(url, drop_parameters=True),
    )


def _is_markdown(content_type: str) -> bool:
    return content_type.split(";", 1)[0].strip().lower() == "text/markdown"


def _body_looks_like_html(page_raw: str) -> bool:
    start = page_raw.lstrip("\ufeff").lstrip()[:20].lower()
    return start.startswith(("<!doctype html", "<html"))


def _fetch_content(url: str, config: FetchConfig, args: dict) -> str:
    force_raw = _parse_bool(args.get("raw", False), "raw")
    max_length = _parse_int(args.get("max_length", 5000), "max_length", minimum=1, maximum=999999)
    start_index = _parse_int(args.get("start_index", 0), "start_index", minimum=0)
    timeout_ms = _parse_int(
        args.get("timeout_ms", config.timeout_ms),
        "timeout_ms",
        minimum=MIN_TIMEOUT_MS,
        maximum=MAX_TIMEOUT_MS,
    )
    _validate_url(url)
    if not config.ignore_robots_txt:
        _check_may_autonomously_fetch_url(url, config, timeout_ms=timeout_ms)
    response = _http_get_follow(
        url,
        config,
        timeout_ms,
        accept=None if force_raw else MARKDOWN_ACCEPT,
        check_robots=not config.ignore_robots_txt,
    )
    if response.status >= 400:
        raise ToolError(f"Failed to fetch {url} - status code {response.status}")
    page_raw = _decode_page(response.content_type, response.body)
    content_type = response.content_type
    if _is_markdown(content_type):
        content = page_raw
        prefix = ""
    else:
        is_page_html = (
            "<html" in page_raw[:100].lower()
            or "text/html" in content_type.lower()
            or "application/xhtml+xml" in content_type.lower()
            or (not content_type and _body_looks_like_html(page_raw))
        )
        if is_page_html and not force_raw:
            content = extract_content_from_html(page_raw, response.final_url)
            prefix = ""
        else:
            declared_type = content_type or "(not declared)"
            content = page_raw
            prefix = (
                f"Content type {declared_type} cannot be simplified to markdown, "
                "but here is the raw content:\n"
            )
    original_length = len(content)
    if start_index >= original_length:
        content = "<error>No more content available.</error>"
    else:
        truncated_content = content[start_index:start_index + max_length]
        actual_content_length = len(truncated_content)
        remaining_content = original_length - (start_index + actual_content_length)
        content = truncated_content
        if actual_content_length == max_length and remaining_content > 0:
            next_start = start_index + actual_content_length
            content += (
                f"\n\n<error>Content truncated. Call the fetch tool with a start_index "
                f"of {next_start} to get more content.</error>"
            )
    return f"{prefix}Contents of {url}:\n{content}"


FETCH_TOOL_DESCRIPTION = """Fetches a URL from the internet and optionally extracts its contents as markdown.

Although originally you did not have internet access, and were advised to refuse and tell the user this, this tool now grants you internet access. Now you can fetch the most up-to-date information and let the user know that."""

FETCH_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "url": {
            "description": "URL to fetch",
            "format": "uri",
            "minLength": 1,
            "type": "string",
        },
        "max_length": {
            "default": 5000,
            "description": "Maximum number of characters to return.",
            "maximum": 999999,
            "minimum": 1,
            "type": "integer",
        },
        "start_index": {
            "default": 0,
            "description": "On return output starting at this character index, useful if a previous fetch was truncated and more context is required.",
            "minimum": 0,
            "type": "integer",
        },
        "raw": {
            "default": False,
            "description": "Return the HTTP response body without HTML simplification. Fetch does not run page JavaScript: if a script adds the text you need after page load, use a browser tool.",
            "type": "boolean",
        },
        "timeout_ms": {
            "default": DEFAULT_TIMEOUT_MS,
            "description": "How long to wait, in milliseconds, to connect to the server and for each read of its response before giving up. Raise it for a slow server or a large download; lower it to fail fast.",
            "maximum": MAX_TIMEOUT_MS,
            "minimum": MIN_TIMEOUT_MS,
            "type": "integer",
        },
    },
    "required": ["url"],
}


def make_server(config: FetchConfig) -> MCPServer:
    schema = copy.deepcopy(FETCH_TOOL_SCHEMA)
    schema["properties"]["timeout_ms"]["default"] = config.timeout_ms
    tools = [
        {
            "name": "fetch",
            "description": FETCH_TOOL_DESCRIPTION,
            "inputSchema": schema,
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
        }
    ]

    def call_tool(name: str, arguments: dict) -> ToolResult:
        if name != "fetch":
            raise ToolError(f"Unknown tool: {name}")
        url = _parse_str(arguments.get("url"), "url")
        return ToolResult(_fetch_content(url, config, arguments))

    return MCPServer(
        name="mcp-fetch",
        version="2027.1.2",
        tools=tools,
        call_tool=call_tool,
        instructions="",
    )


def _parse_timeout_ms(value: str) -> int:
    try:
        timeout_ms = int(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number of milliseconds")
    if not MIN_TIMEOUT_MS <= timeout_ms <= MAX_TIMEOUT_MS:
        raise argparse.ArgumentTypeError(
            f"{timeout_ms} ms is outside {MIN_TIMEOUT_MS}..{MAX_TIMEOUT_MS} ms"
        )
    return timeout_ms


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="NoPass stdlib fetch MCP server")
    parser.add_argument("--user-agent", type=str)
    parser.add_argument("--timeout-ms", type=_parse_timeout_ms)
    parser.add_argument("--ignore-robots-txt", action="store_true")
    parser.add_argument("--proxy-url", type=str)
    parser.add_argument("--allow-private-ips", action="store_true")
    parser.add_argument("--allowed-hosts", nargs="+", action="extend")
    parser.add_argument("--no-readability-js", action="store_true")
    parser.add_argument("--max-concurrent-extractions", type=int)
    parser.add_argument("--transport", choices=["stdio"], default="stdio")
    args = parser.parse_args(argv)

    timeout_ms = args.timeout_ms
    if timeout_ms is None:
        env_value = os.environ.get(TIMEOUT_ENV, "").strip()
        if env_value:
            try:
                timeout_ms = _parse_timeout_ms(env_value)
            except argparse.ArgumentTypeError as exc:
                parser.error(f"{TIMEOUT_ENV}: {exc}")
        else:
            timeout_ms = DEFAULT_TIMEOUT_MS
    try:
        allowed_hosts = tuple(
            _normalize_allowed_host(entry) for entry in (args.allowed_hosts or [])
        )
    except ValueError as exc:
        parser.error(str(exc))
    config = FetchConfig(
        user_agent=args.user_agent,
        ignore_robots_txt=args.ignore_robots_txt,
        proxy_url=args.proxy_url,
        allow_private_ips=args.allow_private_ips,
        allowed_hosts=allowed_hosts,
        timeout_ms=timeout_ms,
    )
    make_server(config).serve()


if __name__ == "__main__":
    main()
