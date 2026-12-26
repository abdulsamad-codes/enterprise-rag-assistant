"""Deliver the finished chat page, with strict rules for the browser.

The files are checked and read once, at the start. After that only these exact addresses exist,
so no request can reach another file, whatever it asks for.
"""

import re
from pathlib import Path

from fastapi import APIRouter, Response

# Fixed here, because Python would ask the computer, and on Windows other programs change its list.
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
# No dot at the start (.env), and nothing that has a meaning in an address.
SAFE_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
HEADERS = {
    # The browser runs and loads only what comes from this service, and sends only to it.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # The same as frame-ancestors, for browsers that do not know it.
    "X-Frame-Options": "DENY",
}


class PageError(ValueError):
    """The folder is not a finished page. The message is ours and never holds the path."""


def read_page(folder: str) -> dict[str, Response]:
    """Return the reply for every address of the page. Refuse a folder with anything else in it."""
    root = Path(folder)
    try:
        files = _files(root, "/")
        if (root / "assets").is_dir():
            files |= _files(root / "assets", "/assets/")
    except OSError:
        files = {}  # Missing or not readable: the same message as for an empty folder.
    if "/index.html" not in files:
        raise PageError("PAGE_DIR must be the folder of the finished page, which holds index.html")
    files["/"] = files.pop("/index.html")
    return files


def _files(folder: Path, address: str) -> dict[str, Response]:
    found = {}
    for path in folder.iterdir():
        if address == "/" and path.name == "assets" and path.is_dir() and not _is_link(path):
            continue  # Read separately.
        kind = TYPES.get(path.suffix)
        second_page = path.suffix == ".html" and address + path.name != "/index.html"
        if not kind or second_page or not SAFE_NAME.fullmatch(path.name) or _is_link(path):
            # Everything here becomes public, so a file we do not know is never just left out.
            raise PageError(
                "PAGE_DIR holds something that is not part of the finished page: "
                "give the folder that the build wrote, usually ui/dist"
            )
        # The names in assets change with their content. The others keep theirs.
        cache = "public, max-age=31536000, immutable" if address == "/assets/" else "no-cache"
        found[address + path.name] = Response(
            path.read_bytes(), media_type=kind, headers={**HEADERS, "Cache-Control": cache}
        )
    return found


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def page_router(page: dict[str, Response]) -> APIRouter:
    router = APIRouter()
    for address, reply in page.items():
        router.add_api_route(
            address, _always(reply), methods=["GET", "HEAD"], include_in_schema=False
        )
    return router


def _always(reply: Response):
    async def send() -> Response:
        # A new one each time: the framework may add to the reply it is given.
        return Response(reply.body, headers=dict(reply.headers))

    return send
