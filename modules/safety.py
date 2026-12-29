"""Limits on what a tool caller can make the MCP host read, write or fetch."""

import ipaddress
import os
import re
import socket
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# True when clients connect over HTTP. main() clears it for stdio, where the caller
# is a process the user launched on this machine.
remote = True

_TOKEN = re.compile(r"(X-Plex-Token(?:=|%3D|\"?\s*[:=]\s*\"?))[A-Za-z0-9_-]+", re.IGNORECASE)


def env_flag(name):
    """Read a boolean setting, rejecting unknown values instead of assuming false."""
    value = os.environ.get(name, "").strip().lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("", "false", "0", "no", "off"):
        return False
    raise ValueError(f"{name} must be true or false, not '{value}'")


def without_token(url):
    """Drop the Plex token from a URL's query string."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() != "x-plex-token"]
    return urlunsplit(parts._replace(query=urlencode(query)))


def redact(text, token=None):
    """Mask Plex tokens in free text such as server logs."""
    if token:
        text = text.replace(token, "[redacted]")
    return _TOKEN.sub(r"\1[redacted]", text)


def allowed_path(path):
    """Resolve a path, confined to MCP_FILES_DIR when it is set.

    HTTP callers get no file access without MCP_FILES_DIR.
    """
    root = os.environ.get("MCP_FILES_DIR", "").strip()
    if root:
        root = Path(root).expanduser().resolve()
        resolved = (root / Path(path).expanduser()).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("Path is outside MCP_FILES_DIR")
        return resolved
    if remote:
        raise ValueError("Local file access is disabled over HTTP. Set MCP_FILES_DIR to allow one directory.")
    return Path(path).expanduser().resolve()


def _is_image(header):
    return (header.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM"))
            or (header[:4] == b"RIFF" and header[8:12] == b"WEBP"))


def image_file(path):
    """Return a readable image path, refusing any other kind of file."""
    resolved = allowed_path(path)
    if not resolved.is_file():
        raise ValueError(f"Image file not found: {path}")
    with open(resolved, "rb") as f:
        if not _is_image(f.read(12)):
            raise ValueError("File is not a PNG, JPEG, GIF, WebP or BMP image")
    return str(resolved)


def output_file(directory, name):
    """Return a path for a new file, keeping media titles from altering the directory."""
    name = re.sub(r"[^\w .()-]", "_", name).strip(" .")[:150] or "image"
    return str(allowed_path(Path(directory) / f"{name}.jpg"))


def image_url(url):
    """Accept only http(s) URLs on public hosts, as Plex fetches them from inside the network.

    This is a check at request time: Plex resolves the name again when it downloads.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Image URL must be a full http or https URL")
    if env_flag("MCP_ALLOW_PRIVATE_IMAGE_URLS"):
        return url
    try:
        found = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("Image URL host could not be resolved") from None
    for entry in found:
        address = ipaddress.ip_address(entry[4][0].split("%")[0])
        address = getattr(address, "ipv4_mapped", None) or address
        if not address.is_global or address.is_multicast:
            raise ValueError("Image URL points to a private address. "
                             "Set MCP_ALLOW_PRIVATE_IMAGE_URLS=true to allow this.")
    return url
