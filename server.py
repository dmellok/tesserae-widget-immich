"""picture_immich, full-bleed photos from one or more Immich servers.

A "library" is a saved connection to an Immich server: name, URL, and
API key. Connections live in ``libraries.json`` inside the plugin's
``data_dir``; API keys are wrapped with the host's ``SecretBox`` so
they never sit in plaintext on disk. The admin pages under
``/plugins/picture_immich/`` let the user CRUD libraries; cell options
pick a library + mode per cell.

Modes:
* ``memory``       — today's "on this day" memory (Immich's
  ``/api/memories``). Returns an asset taken on this calendar day in
  a previous year. Falls back to ``random`` when no memory exists for
  the date.
* ``random``       — random asset from the whole library
  (``POST /api/search/random``; legacy ``GET /api/assets/random``
  fallback for pre-v3 servers).
* ``random_album`` — random asset from a specific album
  (``POST /api/search/random`` with ``albumIds``; legacy
  ``GET /api/albums/<id>`` embedded-assets fallback for pre-v3).
* ``random_tag``   — random asset carrying a specific tag
  (``POST /api/search/random`` with ``tagIds``; no legacy fallback).
  The tag picker reads ``GET /api/tags``, which needs the API key's
  ``tag.read`` permission.

The browser/panel client never sees the API key. All image fetches go
through ``GET /plugins/picture_immich/image/<library_id>/<asset_id>``,
which proxies to Immich's preview endpoint with the stored key.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import logging
import math
import os
import random
import re
import secrets
import time
import urllib.parse
import warnings
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

import io
import urllib.error
import urllib.request

from PIL import Image, ImageOps, UnidentifiedImageError

from app.plugin_http import fetch_json
from app.tz_resolve import app_timezone

# HEIC / HEIF support is optional but high-value: most iPhone photos
# arrive HEIC, and Immich v2.x serves only the original file. When
# ``pillow-heif`` is installed in the Tesserae environment we
# register it with Pillow at import time so the proxy can decode
# + transcode HEIC the same way it handles JPEG. Without it, HEIC
# assets surface as a blank tile and the README points the
# operator at ``pip install pillow-heif``.
try:
    import pillow_heif  # type: ignore[import-not-found]

    pillow_heif.register_heif_opener()
    _HEIF_AVAILABLE = True
except ImportError:
    _HEIF_AVAILABLE = False

# Cap on the long edge of the downscaled JPEG the proxy serves to the
# panel. Bigger than any panel we ship today, smaller than a typical
# phone original. Keeps push payloads to a sensible size without
# softening the image more than the panel itself would.
PROXY_MAX_EDGE_PX = 2000
PROXY_JPEG_QUALITY = 88
# Full resolution reads the original first, with a 4K fallback size for hosts
# that do not pass the cell dimensions.
PROXY_FULL_MAX_EDGE_PX = 3840
# Full resolution reads the original first. Past this it is left alone and a
# preview is shown: the whole file is held in memory to be resized.
FULL_ORIGINAL_MAX_BYTES = 64 * 1024 * 1024
PROXY_FULL_JPEG_QUALITY = 92
# Long edge of a Lineups preview.
THUMB_MAX_EDGE_PX = 320
# When the cell's size is known the photo is sized to cover it instead: a 4K
# TV gets a 4K photo, an 800 x 480 tag about 800 px. Immich's preview (1440 px
# on the short edge by default) is used when it is big enough, otherwise the
# original. The edge bound only guards against absurd sizes.
CELL_MAX_EDGE_PX = 8192
CELL_JPEG_QUALITY = 90
# Preview cascade. Immich exposes the same ``/api/assets/<id>/thumbnail``
# endpoint with a ``?size=...`` switch (see Immich OpenAPI spec
# 3.0.0-rc.2, AssetMediaSize enum: original / fullsize / preview /
# thumbnail). ``original`` returns 400, the documented sizes return
# 200 only after the host's thumbnail-generation job has processed
# the asset; otherwise we get 404 "Asset media not found".
#
# Strategy: try ``preview`` first (best balance of fidelity + size,
# transcoded to JPEG server-side so HEIC just works), fall back to
# ``thumbnail`` (smaller but always covers the cases where preview
# wasn't generated), and finally fall back to the original bytes
# we transcode locally for assets whose derivatives don't exist
# yet (new uploads, jobs queue paused, etc.).
IMMICH_THUMB_CASCADE = (
    "/api/assets/{asset_id}/thumbnail?size=preview",
    "/api/assets/{asset_id}/thumbnail?size=thumbnail",
)
IMMICH_ORIGINAL = "/api/assets/{asset_id}/original"

logger = logging.getLogger(__name__)

LIBRARIES_FILE = "libraries.json"
HTTP_TIMEOUT_S = 12
PROXY_TIMEOUT_S = 30
_LIBRARY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")


# ----- data_dir + libraries store -------------------------------------


def _data_dir() -> Path:
    registry = current_app.config["PLUGIN_REGISTRY"]
    plugin = registry.get("picture_immich")
    if plugin is None:
        raise RuntimeError("picture_immich plugin not registered")
    path: Path = plugin.data_dir
    path.mkdir(parents=True, exist_ok=True)
    return path


def _libraries_path(data_dir: Path) -> Path:
    return data_dir / LIBRARIES_FILE


def _secret_box() -> Any:
    return current_app.config.get("SECRET_BOX")


def _load_libraries(data_dir: Path) -> list[dict[str, Any]]:
    """Return the raw on-disk list. Keys stay wrapped here; callers
    that need the plaintext token call ``_unwrap_token``."""
    path = _libraries_path(data_dir)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        logger.warning("picture_immich: libraries.json unreadable; treating as empty")
        return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            out.append(entry)
    return out


def _save_libraries(data_dir: Path, libraries: list[dict[str, Any]]) -> None:
    path = _libraries_path(data_dir)
    path.write_text(json.dumps(libraries, indent=2, sort_keys=True), encoding="utf-8")


def _wrap_token(plain: str) -> str:
    box = _secret_box()
    if box is None or not plain:
        return plain
    return str(box.wrap(plain))


def _unwrap_token(stored: str) -> str:
    box = _secret_box()
    if box is None or not stored:
        return stored
    try:
        return str(box.unwrap(stored))
    except Exception:
        logger.warning(
            "picture_immich: stored API key can't be decrypted; treating as empty"
        )
        return ""


def _by_id(data_dir: Path, library_id: str) -> dict[str, Any] | None:
    for lib in _load_libraries(data_dir):
        if lib.get("id") == library_id:
            return lib
    return None


def _public_view(library: dict[str, Any]) -> dict[str, Any]:
    """Strip the wrapped key out of a record for cell-editor / template
    consumption. Indicates whether a key is set without leaking it."""
    return {
        "id": library.get("id", ""),
        "name": library.get("name", ""),
        "url": library.get("url", ""),
        "has_key": bool(library.get("api_key_secret")),
    }


def _new_id(existing: list[dict[str, Any]]) -> str:
    taken = {lib.get("id") for lib in existing}
    while True:
        candidate = secrets.token_hex(3)
        if candidate not in taken:
            return candidate


# ----- Immich API helpers ---------------------------------------------


def _api_headers(api_key: str) -> dict[str, str]:
    return {
        "x-api-key": api_key,
        "Accept": "application/json",
        "User-Agent": "tesserae-picture_immich/0.1",
    }


def _post_json(
    url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
) -> Any:
    """POST a JSON body and decode the JSON response.

    ``app.plugin_http.fetch_json`` is GET-only, and Immich's random
    search (the v3 replacement for the removed ``GET /api/assets/random``)
    is a POST, so this is the one call that needs its own request."""
    data = json.dumps(body).encode("utf-8")
    req_headers = dict(headers)
    req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ping(url: str, api_key: str) -> tuple[bool, str]:
    """Return ``(ok, message)``. Used by the admin "Test" button."""
    base = url.rstrip("/")
    try:
        fetch_json(
            f"{base}/api/server/ping",
            headers=_api_headers(api_key),
            timeout=HTTP_TIMEOUT_S,
        )
        return True, "Reachable."
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _list_albums(library: dict[str, Any]) -> list[dict[str, Any]]:
    base = library.get("url", "").rstrip("/")
    if not base:
        return []
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not key:
        return []
    try:
        payload = fetch_json(
            f"{base}/api/albums",
            headers=_api_headers(key),
            timeout=HTTP_TIMEOUT_S,
        )
    except Exception as exc:
        logger.info(
            "picture_immich: list_albums failed for %s: %s", library.get("id"), exc
        )
        return []
    if not isinstance(payload, list):
        return []
    out: list[dict[str, Any]] = []
    for a in payload:
        if isinstance(a, dict) and isinstance(a.get("id"), str):
            out.append({"id": a["id"], "name": a.get("albumName") or a["id"]})
    return out


def _list_tags(library: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Return ``(tags, hint)``. ``hint`` is set when the server refused
    the listing, so the picker can say why it is empty. Tags are
    hierarchical in Immich; ``value`` is the full ``Parent/Child`` path,
    which keeps two same-named children of different parents apart."""
    base = library.get("url", "").rstrip("/")
    if not base:
        return [], None
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not key:
        return [], None
    try:
        payload = fetch_json(
            f"{base}/api/tags",
            headers=_api_headers(key),
            timeout=HTTP_TIMEOUT_S,
        )
    except urllib.error.HTTPError as exc:
        logger.info(
            "picture_immich: list_tags failed for %s: HTTP %s",
            library.get("id"),
            exc.code,
        )
        if exc.code in (401, 403):
            return [], "API key needs the tag.read permission"
        return [], None
    except Exception as exc:
        logger.info(
            "picture_immich: list_tags failed for %s: %s", library.get("id"), exc
        )
        return [], None
    if not isinstance(payload, list):
        return [], None
    out: list[dict[str, Any]] = []
    for t in payload:
        if isinstance(t, dict) and isinstance(t.get("id"), str):
            out.append(
                {"id": t["id"], "name": t.get("value") or t.get("name") or t["id"]}
            )
    out.sort(key=lambda t: str(t["name"]).casefold())
    return out, None


# ----- Orientation ----------------------------------------------------
#
# ``orientation`` keeps photos of one shape; ``any`` (the default) keeps them
# all. ``auto`` matches the cell's shape on each frame when the dashboard is
# on both portrait and landscape frames (``ctx["frame_shapes"]``) and keeps
# every shape otherwise; ``frame`` always matches the cell. Matching keeps
# square photos too, and when no candidate has the shape any photo is shown
# rather than none.
#
# ``portrait``, ``landscape`` and ``square`` are strict, as in the other
# photo widgets: a photo of another shape (or of no known shape) is never
# shown. Immich's search has no shape filter, so the widget filters what
# Immich returns and asks again, a bounded number of times; when nothing of
# the shape turns up the cell says so instead of showing something else.

SQUARE_TOLERANCE = 0.05  # width / height this close to 1 counts as square
SEARCH_BATCH = 20  # random photos Immich is asked for at a time
STRICT_SEARCH_TRIES = 4  # batches searched for a fixed shape before giving up
SPLIT_RETRY_TIMEOUT_S = 2  # per call when looking for an optional second image
FRAMING_MAX_BYTES = 1024 * 1024  # cap each optional metadata response
STRICT_BUCKET_TRIES = 6  # album time buckets read for a fixed shape


class StrictShapes(frozenset):  # type: ignore[type-arg]
    """The shapes of a fixed orientation: only these are ever shown."""


class NoShapeMatchError(RuntimeError):
    """Immich answered with photos, none of the fixed shape asked for."""


def _shape_of(width: Any, height: Any) -> str | None:
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (width, height)):
        return None
    if width <= 0 or height <= 0:
        return None
    ratio = width / height
    if abs(ratio - 1.0) <= SQUARE_TOLERANCE:
        return "square"
    return "landscape" if ratio > 1 else "portrait"


def _asset_shape(asset: dict[str, Any]) -> str | None:
    """A photo's shape as displayed. Immich's ``width`` / ``height`` already
    follow the EXIF rotation; older servers only have the EXIF size, which is
    swapped for a sideways orientation (5 to 8)."""
    shape = _shape_of(asset.get("width"), asset.get("height"))
    if shape:
        return shape
    exif = asset.get("exifInfo")
    if not isinstance(exif, dict):
        return None
    w, h = exif.get("exifImageWidth"), exif.get("exifImageHeight")
    if str(exif.get("orientation") or "") in ("5", "6", "7", "8"):
        w, h = h, w
    return _shape_of(w, h)


def _wanted_shapes(options: dict[str, Any], ctx: dict[str, Any]) -> frozenset[str] | None:
    """The photo shapes this render keeps, or None for every shape. A fixed
    shape comes back as ``StrictShapes``. Unset reads as the default, Any, in
    a render and in a Lineups listing alike."""
    orientation = str(options.get("orientation") or "any").strip().lower()
    if orientation in ("portrait", "landscape", "square"):
        return StrictShapes({orientation})
    if orientation == "auto":
        if not {"landscape", "portrait"} <= set(ctx.get("frame_shapes") or ()):
            return None
    elif orientation != "frame":
        return None

    w, h = _frame_size(ctx)
    if w <= 0 or h <= 0 or w == h:
        return None
    return frozenset({"landscape" if w > h else "portrait", "square"})


def _size(ctx: dict[str, Any], prefix: str) -> tuple[int, int]:
    try:
        return int(ctx.get(f"{prefix}_w") or 0), int(ctx.get(f"{prefix}_h") or 0)
    except (TypeError, ValueError):
        return 0, 0


def _frame_size(ctx: dict[str, Any]) -> tuple[int, int]:
    w, h = _size(ctx, "cell")
    return (w, h) if w > 0 and h > 0 else _size(ctx, "panel")


def _render_pick(
    asset: dict[str, Any],
    candidates: list[dict[str, Any]],
    *,
    memory_year: int | None = None,
    shape: str | None = None,
    retry: Callable[[], list[dict[str, Any]] | None] | None = None,
) -> dict[str, Any]:
    is_image = str(asset.get("type") or "IMAGE").upper() == "IMAGE" and not asset.get("isTrashed")
    return {
        "asset_id": asset.get("id"),
        "source": asset,  # server only, for the edit flag and displayed dimensions
        "taken_at": asset.get("localDateTime") or asset.get("fileCreatedAt"),
        "memory_year": memory_year,
        "mime": asset.get("originalMimeType"),
        "location": _location_of(asset),
        "place": _place_of(asset),
        "is_image": is_image,
        "shape": (shape or _asset_shape(asset)) if is_image else None,
        "candidates": candidates,
        "retry": retry,
    }


def _split_pair(
    asset: dict[str, Any], size: tuple[int, int], avoid: frozenset[str] = frozenset()
) -> tuple[str, str] | None:
    frame_shape = _shape_of(*size)
    photo_shape = asset.get("shape")
    if (frame_shape, photo_shape) not in (("landscape", "portrait"), ("portrait", "landscape")):
        return None

    def mate_from(candidates: list[dict[str, Any]]) -> str | None:
        # The proxy may serve a JPEG preview even when the original
        # format is unavailable to the local decoder.
        mates = {
            candidate_id
            for candidate in candidates
            if isinstance(candidate, dict)
            and isinstance(candidate_id := candidate.get("id"), str)
            and _ASSET_ID_RE.fullmatch(candidate_id)
            and candidate_id != asset["asset_id"]
            and str(candidate.get("type") or "IMAGE").upper() == "IMAGE"
            and not candidate.get("isTrashed")
            and _asset_shape(candidate) == photo_shape
        }
        return random.choice(sorted(mates - avoid or mates)) if mates else None

    mate = mate_from(asset.get("candidates") or [])
    if mate is None and (retry := asset.get("retry")):
        mate = mate_from(retry() or [])
    if mate is None:
        return None
    return ("row" if frame_shape == "landscape" else "column"), mate


def _prefer_shape(
    pool: list[Any], shapes: frozenset[str] | None, shape_of: Any = _asset_shape
) -> list[Any]:
    """The pool's photos of a wanted shape. When none are, the whole pool for
    Auto and Match the frame, and nothing for a fixed shape."""
    if not shapes:
        return pool
    kept = [item for item in pool if shape_of(item) in shapes]
    if kept or isinstance(shapes, StrictShapes):
        return kept
    return pool


def _shaped_search(
    base: str,
    key: str,
    album_id: str | list[str] | None = None,
    tag_id: str | list[str] | None = None,
    shapes: frozenset[str] | None = None,
) -> list[dict[str, Any]] | None:
    """Random photos from Immich narrowed to ``shapes``: None when Immich
    did not answer, an empty list when it has nothing to offer.

    For a fixed shape, a batch with none of it is asked for again, up to
    ``STRICT_SEARCH_TRIES`` batches; a batch smaller than asked for is all
    there is, so the search stops there. Photos but none of the shape raises
    ``NoShapeMatchError``."""
    strict = isinstance(shapes, StrictShapes)
    seen_photos = False
    for attempt in range(STRICT_SEARCH_TRIES if strict else 1):
        payload = _fetch_random_assets(base, key, album_id, tag_id)
        if payload is None:
            if attempt == 0:
                return None
            break
        pool = [a for a in payload if isinstance(a, dict) and a.get("id")]
        kept = _prefer_shape(pool, shapes)
        if kept or not strict:
            return kept
        seen_photos = seen_photos or bool(pool)
        if len(payload) < SEARCH_BATCH:
            break
    if seen_photos:
        raise NoShapeMatchError
    return []


def _pick_asset_memory(
    library: dict[str, Any], shapes: frozenset[str] | None = None
) -> dict[str, Any] | None:
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not (base and key):
        return None
    today = datetime.now(tz=UTC).date().isoformat()
    try:
        payload = fetch_json(
            f"{base}/api/memories?for={today}",
            headers=_api_headers(key),
            timeout=HTTP_TIMEOUT_S,
        )
    except Exception as exc:
        logger.info("picture_immich: memories fetch failed: %s", exc)
        return None
    if not isinstance(payload, list):
        return None
    # Flatten ``memories[].assets[]`` and pick one at random. The
    # memory wrapping (year banner etc.) is up to the client; the
    # server hands back a single chosen asset.
    flat: list[dict[str, Any]] = []
    for memory in payload:
        if not isinstance(memory, dict):
            continue
        assets = memory.get("assets")
        year_offset = (
            memory.get("data", {}).get("year")
            if isinstance(memory.get("data"), dict)
            else None
        )
        if isinstance(assets, list):
            photos = [
                asset for asset in assets
                if isinstance(asset, dict) and isinstance(asset.get("id"), str)
            ]
            flat.extend(
                {"asset": asset, "memory_year": year_offset, "candidates": photos}
                for asset in photos
            )
    if not flat:
        return None
    flat = _prefer_shape(flat, shapes, lambda item: _asset_shape(item["asset"]))
    if not flat:
        return None  # no memory of a fixed shape: the caller picks at random
    chosen = random.choice(flat)  # noqa: S311  (display-only, not crypto)
    asset = chosen["asset"]
    # Memories assets come straight off the asset table with no exif
    # join (``selectAll('asset')`` in Immich's memory repository), so
    # the location has to come from the asset-detail endpoint. Skip the
    # extra fetch when exif WAS embedded and simply has no place data.
    place_from = asset
    if _location_of(asset) is None and not isinstance(asset.get("exifInfo"), dict):
        place_from = _detail_asset(base, key, asset["id"]) or asset
    pick = _render_pick(
        {**asset, "exifInfo": place_from.get("exifInfo")},
        chosen["candidates"],
        memory_year=chosen.get("memory_year"),
        shape=_asset_shape(asset) or _asset_shape(place_from),
    )
    # Memory assets have always used Immich's preview cascade on hosts
    # without a HEIF decoder. Keep the primary eligible for that preview.
    pick.pop("mime")
    return pick


# Immich reverse-geocodes to English country names; ``{cc}`` in a caption
# format shows the ISO 3166 alpha-2 code instead, falling back to the name
# when it isn't listed here.
_COUNTRY_CODES: dict[str, str] = {
    "Argentina": "AR", "Australia": "AU", "Austria": "AT", "Belgium": "BE",
    "Bolivia": "BO", "Brazil": "BR", "Canada": "CA", "Chile": "CL",
    "China": "CN", "Colombia": "CO", "Croatia": "HR", "Czechia": "CZ",
    "Denmark": "DK", "France": "FR", "Germany": "DE", "Greece": "GR",
    "Hong Kong": "HK", "Hungary": "HU", "Iran": "IR", "Ireland": "IE",
    "Italy": "IT", "Japan": "JP", "Luxembourg": "LU", "Malaysia": "MY",
    "Mexico": "MX", "Norway": "NO", "Paraguay": "PY", "Peru": "PE",
    "Poland": "PL", "Portugal": "PT", "Singapore": "SG", "South Korea": "KR",
    "Spain": "ES", "Sweden": "SE", "Switzerland": "CH", "Thailand": "TH",
    "The Netherlands": "NL", "Netherlands": "NL",
    "United Arab Emirates": "AE", "United Kingdom": "GB",
    "United States": "US", "Uruguay": "UY", "Vatican": "VA",
}


def _place_of(asset: dict[str, Any]) -> dict[str, str] | None:
    """The same ``exifInfo`` fields ``_location_of`` joins, kept apart (plus
    the country's ISO code) so a caption format can pick them one by one.
    Only the non-empty ones are present."""
    exif = asset.get("exifInfo")
    if not isinstance(exif, dict):
        return None
    place: dict[str, str] = {}
    for key in ("city", "state", "country"):
        value = exif.get(key)
        if isinstance(value, str) and value.strip():
            place[key] = value.strip()
    if "country" in place:
        place["cc"] = _COUNTRY_CODES.get(place["country"], place["country"])
    return place or None


_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)
_CAPTION_TOKEN = re.compile(r"\{(\w+)\}")


def _caption_values(
    *,
    taken_at: str | None,
    place: dict[str, str] | None,
    library_name: str | None,
    memory_year: int | None,
) -> dict[str, str]:
    """Every ``{token}`` a caption format may use, minus the empty ones.
    The date's wall-clock fields are used as stored: ``taken_at`` is
    Immich's ``localDateTime`` (the time where the photo was taken)."""
    values: dict[str, str] = dict(place or {})
    if library_name:
        values["library"] = library_name
    if memory_year:
        values["memory"] = f"{memory_year} year{'' if memory_year == 1 else 's'} ago"
    if isinstance(taken_at, str):
        try:
            dt = datetime.fromisoformat(taken_at.replace("Z", "+00:00"))
        except ValueError:
            dt = None
        if dt is not None:
            values.update(
                {
                    "YYYY": f"{dt.year:04d}",
                    "YY": f"{dt.year % 100:02d}",
                    "MMMM": _MONTHS[dt.month - 1],
                    "MMM": _MONTHS[dt.month - 1][:3],
                    "MM": f"{dt.month:02d}",
                    "M": str(dt.month),
                    "DD": f"{dt.day:02d}",
                    "D": str(dt.day),
                }
            )
    return values


def _format_caption(fmt: str, values: dict[str, str]) -> str:
    """Fill ``{token}``s in ``fmt`` from ``values``, leaving out what's empty.

    The text between two tokens is a separator: it is printed only between
    two tokens that are both shown, using the separator that follows the
    last one shown (so ``{city}, {state}, {cc}`` without a state reads
    ``Otterlo, NL``). Text before the first token and after the last one is
    always printed, unless nothing at all is shown. Unknown ``{words}``
    stay as literal text."""
    names: list[str] = []
    literals: list[str] = []
    pos = 0
    for m in _CAPTION_TOKEN.finditer(fmt):
        if m.group(1) not in _CAPTION_TOKENS:
            continue
        literals.append(fmt[pos:m.start()])
        names.append(m.group(1))
        pos = m.end()
    literals.append(fmt[pos:])
    shown = [i for i, name in enumerate(names) if values.get(name)]
    if not shown:
        return ""
    out = literals[0]
    for n, i in enumerate(shown):
        if n:
            out += literals[shown[n - 1] + 1]
        out += values[names[i]]
    return out + literals[-1]


# Tokens a caption format understands (documented in the README).
_CAPTION_TOKENS = frozenset(
    ("YYYY", "YY", "MMMM", "MMM", "MM", "M", "DD", "D")
    + ("city", "state", "country", "cc", "library", "memory")
)


def _location_of(asset: dict[str, Any]) -> str | None:
    """Human place string from the asset's ``exifInfo``. Immich
    reverse-geocodes GPS tags into city / state / country. Search
    responses only carry ``exifInfo`` when the request asks for it
    (``withExif``); memories responses never do, hence
    ``_detail_asset``."""
    exif = asset.get("exifInfo")
    if not isinstance(exif, dict):
        return None
    parts = [
        str(v).strip()
        for v in (exif.get("city"), exif.get("state"), exif.get("country"))
        if isinstance(v, str) and v.strip()
    ]
    # ``dict.fromkeys`` dedupes city-state places like Singapore
    # while keeping order.
    return ", ".join(dict.fromkeys(parts)) or None


def _detail_asset(
    base: str, key: str, asset_id: str, *, held: bool = False
) -> dict[str, Any] | None:
    """Fetch ``GET /api/assets/{id}`` (which always loads the exif
    relation) so the caller can read the place from it. One extra round trip, paid
    only when the asset payload in hand had no ``exifInfo``."""
    try:
        payload = fetch_json(
            f"{base}/api/assets/{urllib.parse.quote(asset_id, safe='')}",
            headers=_api_headers(key),
            timeout=2 if held else HTTP_TIMEOUT_S,
            retries=0 if held else 1,
        )
    except Exception as exc:
        logger.info(
            "picture_immich: asset detail fetch failed for %s: %s", asset_id, exc
        )
        # A timeout or a busy server does not mean today's photo is gone.
        # The image proxy may still be able to serve it without a caption.
        if held and not (isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 404, 410)):
            return {"id": asset_id}
        return None
    return payload if isinstance(payload, dict) else None


def _is_browser_friendly(mime: str | None) -> bool:
    """JPEG / PNG / WebP / GIF render in every browser engine without
    extra decoders. HEIC needs pillow-heif (not bundled) so we'd
    rather pick a different asset."""
    if not isinstance(mime, str):
        return False
    mime = mime.lower()
    return any(
        mime.endswith(suffix) for suffix in ("/jpeg", "/jpg", "/png", "/webp", "/gif")
    )


def _missing_decoder(asset: dict[str, Any]) -> bool:
    mime = asset.get("mime")
    return not _HEIF_AVAILABLE and isinstance(mime, str) and "heic" in mime.lower()


def _fetch_random_assets(
    base: str,
    key: str,
    album_id: str | list[str] | None = None,
    tag_id: str | list[str] | None = None,
    *,
    timeout: float = HTTP_TIMEOUT_S,
) -> list[dict[str, Any]] | None:
    """Fetch a batch of random assets, tolerant of the Immich API changes.

    Immich v3 reworked both paths this widget relied on:

    * ``GET /api/assets/random`` was removed in favour of
      ``POST /api/search/random`` (body ``{"size": N}``).
    * ``GET /api/albums/{id}`` no longer embeds an ``assets`` array
      (``AlbumResponseDto`` now carries only ``assetCount``); album assets
      come from ``POST /api/search/random`` with ``albumIds``.

    So the v3 path is one endpoint for both cases: POST search/random, with
    ``albumIds`` added when ``album_id`` is given. Fall back to the legacy
    GET (whole-library random, or the album detail's embedded ``assets``)
    for pre-v3 servers. Returns the asset list, or ``None`` when both paths
    fail (network / auth / an even older server).

    ``tag_id`` adds ``tagIds`` the same way. Like ``albumIds`` it is one of
    the flat filters Immich v3.2 deprecated in favour of a ``filter``
    object; the flat form is still accepted and is the only one older
    servers understand. There is no legacy fallback for tags (the old
    ``GET /api/assets/random`` can't filter), so a failure returns
    ``None``.

    Either may be a list. Immich returns only assets in every listed album
    that carry every listed tag; the legacy fallback covers one album. A
    search narrowed to albums or tags asks for images only (``type``), as
    the album timeline and the Lineups listings do.

    ``None`` always means the request failed; an empty list means Immich
    answered and nothing matched."""
    headers = _api_headers(key)
    # ``withExif`` matters: without it Immich omits ``exifInfo`` from
    # search results entirely, and the caption loses its reverse-geocoded
    # city / state / country.
    body: dict[str, Any] = {"size": SEARCH_BATCH, "withExif": True}
    album_ids = _ids(album_id)
    tag_ids = _ids(tag_id)
    if album_ids:
        body["albumIds"] = album_ids
    if tag_ids:
        body["tagIds"] = tag_ids
    if album_ids or tag_ids:
        body["type"] = "IMAGE"
    try:
        payload = _post_json(f"{base}/api/search/random", headers, body, timeout)
        if isinstance(payload, list):
            return payload
    except Exception as exc:
        logger.info(
            "picture_immich: search/random failed, trying legacy endpoint: %s", exc
        )
    if tag_ids or len(album_ids) > 1:
        return None
    # Legacy (pre-v3) fallbacks.
    try:
        if album_ids:
            payload = fetch_json(
                f"{base}/api/albums/{urllib.parse.quote(album_ids[0])}",
                headers=headers,
                timeout=timeout,
            )
            assets = payload.get("assets") if isinstance(payload, dict) else None
            return assets if isinstance(assets, list) else None
        payload = fetch_json(
            f"{base}/api/assets/random?count=20",
            headers=headers,
            timeout=timeout,
        )
    except Exception as exc:
        logger.info("picture_immich: random fetch failed: %s", exc)
        return None
    return payload if isinstance(payload, list) else None


def _pick_asset_random(
    library: dict[str, Any], shapes: frozenset[str] | None = None
) -> dict[str, Any] | None:
    """Ask Immich for a bunch of random candidates so we can skip past
    formats Pillow (without pillow-heif) can't decode. Falls through
    to the first asset if every candidate is HEIC."""
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not (base and key):
        return None
    candidates = _shaped_search(base, key, shapes=shapes)
    return _picked(
        candidates or [], ordered=True,
        retry=partial(_fetch_random_assets, base, key, timeout=SPLIT_RETRY_TIMEOUT_S),
    )


# Time buckets tried per render before falling back, for an album whose
# picked bucket holds no images (videos only, say).
_ALBUM_BUCKET_TRIES = 3


def _album_bucket_images(
    base: str, headers: dict[str, str], album_id: str, time_bucket: str, timeout: float
) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"albumId": album_id, "timeBucket": time_bucket})
    cols = fetch_json(f"{base}/api/timeline/bucket?{query}", headers=headers, timeout=timeout)
    if not isinstance(cols, dict) or not isinstance(cols.get("id"), list):
        return []
    n = len(cols["id"])
    return [
        {"id": asset_id, "width": ratio, "height": 1}
        for asset_id, image, gone, ratio in zip(
            cols["id"], cols.get("isImage") or [True] * n,
            cols.get("isTrashed") or [False] * n, cols.get("ratio") or [None] * n,
            strict=False,
        )
        if isinstance(asset_id, str) and image and not gone
    ]


def _album_image_pool(
    base: str, key: str, album_id: str, shapes: frozenset[str] | None = None
) -> tuple[list[dict[str, Any]], list[tuple[str, int]]] | None:
    """Images from one album bucket and the remaining weighted buckets.

    ``POST /api/search/random`` with ``albumIds`` only returns assets owned
    by the API key's user, so on an album shared with someone else their
    photos never come up. The timeline API is what Immich's own album page
    uses and covers every member's assets: ``GET /api/timeline/buckets``
    lists the album's time buckets with a ``count`` each, and
    ``GET /api/timeline/bucket`` answers one bucket in columns (``id``,
    ``isImage``, ``isTrashed``, ...). One bucket is picked weighted by its
    count, so each asset is about equally likely while a render costs two
    calls however many years the album spans. A bucket with no images
    left after skipping videos and trashed assets is swapped for another,
    up to ``_ALBUM_BUCKET_TRIES``. Returns ``None`` when the timeline API is
    unavailable (e.g. an older server) so the caller can fall back.

    With ``shapes``, a bucket's images are narrowed by the ``ratio`` column
    and a bucket with none of those shapes counts as empty; if no bucket
    tried has one, the first bucket's images are returned anyway.

    A fixed shape (``StrictShapes``) reads up to ``STRICT_BUCKET_TRIES``
    buckets and never returns another shape: when every bucket was read and
    none holds it, ``NoShapeMatchError``; when buckets were left unread, or
    the server gave no ``ratio`` to judge by, an empty list, so the caller
    can look further."""
    strict = isinstance(shapes, StrictShapes)
    headers = _api_headers(key)
    quoted = urllib.parse.quote(album_id, safe="")
    unshaped: list[dict[str, Any]] = []
    pool: list[tuple[str, int]] = []
    unsized = False  # some image came without a ratio (an older server)
    try:
        buckets = fetch_json(
            f"{base}/api/timeline/buckets?albumId={quoted}",
            headers=headers,
            timeout=HTTP_TIMEOUT_S,
        )
        if not isinstance(buckets, list):
            return None
        for bucket in buckets:
            time_bucket = bucket.get("timeBucket") if isinstance(bucket, dict) else None
            if not isinstance(time_bucket, str):
                continue
            count = bucket.get("count")
            if isinstance(count, int) and not isinstance(count, bool):
                if count > 0:
                    pool.append((time_bucket, count))
            else:
                pool.append((time_bucket, 1))
        tries = STRICT_BUCKET_TRIES if strict else _ALBUM_BUCKET_TRIES
        for _ in range(min(tries, len(pool))):
            weights = [weight for _, weight in pool]
            index = random.choices(range(len(pool)), weights=weights)[0]  # noqa: S311
            time_bucket, _weight = pool.pop(index)
            images = _album_bucket_images(base, headers, album_id, time_bucket, HTTP_TIMEOUT_S)
            if shapes and images:
                unshaped = unshaped or images
                unsized = unsized or any(_asset_shape(image) is None for image in images)
                images = [image for image in images if _asset_shape(image) in shapes]
            if images:
                return images, pool
    except Exception as exc:
        logger.info("picture_immich: album timeline failed for %s: %s", album_id, exc)
        return (unshaped, pool) if unshaped and not strict else None
    if strict:
        if unshaped and not pool and not unsized:
            raise NoShapeMatchError
        return [], pool
    return unshaped, pool


def _pick_asset_album_timeline(
    base: str, key: str, album_id: str, shapes: frozenset[str] | None = None
) -> dict[str, Any] | None:
    """Random album asset from the timeline listing, with its detail
    (``GET /api/assets/{id}``) for the date, MIME type and place. Without
    pillow-heif, tries a few candidates for a browser-friendly one."""
    images, remaining = _album_image_pool(base, key, album_id, shapes) or ([], [])
    if not images:
        return None
    random.shuffle(images)  # noqa: S311  (display-only)
    chosen: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    by_id = {image["id"]: image for image in images}
    for image in images[:5]:
        asset_id = image["id"]
        try:
            asset = fetch_json(
                f"{base}/api/assets/{urllib.parse.quote(asset_id, safe='')}",
                headers=_api_headers(key),
                timeout=HTTP_TIMEOUT_S,
            )
        except Exception as exc:
            logger.info("picture_immich: asset detail fetch failed for %s: %s", asset_id, exc)
            continue
        if not isinstance(asset, dict) or not asset.get("id"):
            continue
        fallback = fallback or asset
        if _HEIF_AVAILABLE or _is_browser_friendly(asset.get("originalMimeType")):
            chosen = asset
            break
    chosen = chosen or fallback
    if chosen is None:
        return None

    def another_bucket() -> list[dict[str, Any]]:
        index = random.choices(range(len(remaining)), weights=[w for _, w in remaining])[0]
        try:
            return _album_bucket_images(
                base, _api_headers(key), album_id, remaining[index][0], SPLIT_RETRY_TIMEOUT_S
            )
        except Exception:
            # A failed optional read must leave the primary photo usable.
            return []

    return _render_pick(
        chosen, images, shape=_asset_shape(by_id.get(chosen["id"], {})),
        retry=another_bucket if remaining else None,
    )


def _pick_asset_album(
    library: dict[str, Any], album_id: str, shapes: frozenset[str] | None = None
) -> dict[str, Any] | None:
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not (base and key and album_id):
        return None
    picked = _pick_asset_album_timeline(base, key, album_id, shapes)
    if picked is not None:
        return picked
    return _picked(
        _shaped_search(base, key, album_id, shapes=shapes) or [],
        retry=partial(_fetch_random_assets, base, key, album_id, timeout=SPLIT_RETRY_TIMEOUT_S),
    )


def _pick_asset_tag(
    library: dict[str, Any], tag_id: str, shapes: frozenset[str] | None = None
) -> dict[str, Any] | None:
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not (base and key and tag_id):
        return None
    return _picked(
        _shaped_search(base, key, tag_id=tag_id, shapes=shapes) or [],
        retry=partial(_fetch_random_assets, base, key, tag_id=tag_id, timeout=SPLIT_RETRY_TIMEOUT_S),
    )


# ----- Albums and tags ------------------------------------------------
#
# The ``albums_tags`` mode draws from any mix of albums and tags. ``match``
# ``any`` (the default) picks one chosen source, weighted by how many photos
# it holds, then a photo from it. ``all`` asks Immich for photos in every
# chosen album that carry every chosen tag (its search ANDs both filters).
# Cells saved under the old one-source modes (``random_album``,
# ``random_tag``) read as this mode with that one source.

COLLECTION_MODES = ("albums_tags", "random_album", "random_tag")
SOURCE_COUNT_TTL_S = 3600  # how long a source's photo count weights picks
COUNT_FAILURE_TTL_S = 300  # how long a count Immich couldn't give is left alone
TAG_COUNT_PAGE = 250  # photos read to count a tag when statistics are refused
_ANY_PICK_TRIES = 3  # sources tried per render before giving up
# (library id, kind, source id) -> (good until, value). ``album`` and ``tag``
# hold one source's count (None: Immich couldn't say); ``albums`` holds the
# library's album list as {album id: assetCount} (None: the list failed).
_source_counts: dict[tuple[str, str, str], tuple[float, Any]] = {}


class SearchFailedError(RuntimeError):
    """Immich did not answer a search (down, unreachable, refused), as
    opposed to answering with nothing."""


def _ids(value: Any) -> list[str]:
    """A multiselect value as a list of distinct ids. A cell saved while the
    picker held one value has a bare string."""
    raw = value if isinstance(value, list) else [value]
    out: list[str] = []
    for item in raw:
        text = item.strip() if isinstance(item, str) else ""
        if text and text not in out:
            out.append(text)
    return out


def _selection(options: dict[str, Any]) -> tuple[list[str], list[str], str]:
    """``(album ids, tag ids, match)`` for an albums-and-tags cell. An old
    one-source cell keeps that one source, so a tag left from switching
    modes doesn't join an album cell until the cell is saved again."""
    mode = str(options.get("mode") or "").strip()
    albums = [] if mode == "random_tag" else _ids(options.get("album_id"))
    tags = [] if mode == "random_album" else _ids(options.get("tag_id"))
    match = "all" if str(options.get("match") or "").strip() == "all" else "any"
    return albums, tags, match


def _picked(
    pool: list[dict[str, Any]], *,
    ordered: bool = False,
    retry: Callable[[], list[dict[str, Any]] | None] | None = None,
) -> dict[str, Any] | None:
    """Pick from the filtered search results, preferring a browser-friendly
    format when there is no HEIF decoder."""
    if not pool:
        return None
    if not ordered:
        random.shuffle(pool)  # noqa: S311  (display-only)
    chosen = pool[0]
    if not _HEIF_AVAILABLE:
        chosen = next(
            (a for a in pool if _is_browser_friendly(a.get("originalMimeType"))),
            pool[0],
        )
    return _render_pick(chosen, pool, retry=retry if len(pool) >= SEARCH_BATCH else None)


def _count_cached(cache_key: tuple[str, str, str]) -> tuple[bool, Any]:
    hit = _source_counts.get(cache_key)
    if hit and time.time() < hit[0]:
        return True, hit[1]
    return False, None


def _count_store(cache_key: tuple[str, str, str], value: Any) -> None:
    """Keep a count for an hour, or a failure (None) for a few minutes so a
    source Immich can't count is not asked about on every render."""
    ttl = COUNT_FAILURE_TTL_S if value is None else SOURCE_COUNT_TTL_S
    _source_counts[cache_key] = (time.time() + ttl, value)


def _as_count(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _album_counts(library: dict[str, Any]) -> dict[str, int] | None:
    """``{album id: assetCount}`` for the library from one ``GET /api/albums``
    (the list the album picker shows), cached like a count. None when the
    list can't be read."""
    cache_key = (str(library.get("id") or ""), "albums", "")
    known, value = _count_cached(cache_key)
    if known:
        return value
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    counts: dict[str, int] | None = None
    try:
        payload = fetch_json(
            f"{base}/api/albums", headers=_api_headers(key), timeout=HTTP_TIMEOUT_S
        )
        if isinstance(payload, list):
            counts = {}
            for album in payload:
                count = _as_count(album.get("assetCount")) if isinstance(album, dict) else None
                if count is not None and isinstance(album.get("id"), str):
                    counts[album["id"]] = count
    except Exception as exc:
        logger.info("picture_immich: album counts failed for %s: %s", library.get("id"), exc)
    _count_store(cache_key, counts)
    return counts


def _source_count(library: dict[str, Any], kind: str, source_id: str) -> int:
    """Photos in one album or under one tag, cached for an hour. Albums are
    counted from the library's album list, one call for all of them; an album
    the list doesn't hold (one shared with this user, say) is asked for on its
    own. A tag tries ``search/statistics`` (needs the ``asset.statistics``
    permission), then counts one page of up to ``TAG_COUNT_PAGE`` photos, so
    without that permission a bigger tag weighs as that many. Returns 1 when
    Immich can't say, so the source still gets a turn; that answer is kept
    for a few minutes rather than asked for again on every render."""
    cache_key = (str(library.get("id") or ""), kind, source_id)
    known, value = _count_cached(cache_key)
    if known:
        return 1 if value is None else value
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    headers = _api_headers(key)
    count: int | None = None
    try:
        if kind == "album":
            listed = _album_counts(library)
            count = listed.get(source_id) if listed is not None else None
            if count is None:
                album = fetch_json(
                    f"{base}/api/albums/{urllib.parse.quote(source_id, safe='')}"
                    "?withoutAssets=true",
                    headers=headers,
                    timeout=HTTP_TIMEOUT_S,
                )
                count = _as_count(album.get("assetCount")) if isinstance(album, dict) else None
        else:
            body = {"tagIds": [source_id], "type": "IMAGE"}
            try:
                stats = _post_json(
                    f"{base}/api/search/statistics", headers, body, HTTP_TIMEOUT_S
                )
                count = _as_count(stats.get("total")) if isinstance(stats, dict) else None
            except urllib.error.HTTPError:
                count = None
            if count is None:
                page = _post_json(
                    f"{base}/api/search/metadata",
                    headers,
                    {**body, "size": TAG_COUNT_PAGE},
                    HTTP_TIMEOUT_S,
                )
                block = page.get("assets") if isinstance(page, dict) else None
                items = block.get("items") if isinstance(block, dict) else None
                if isinstance(items, list):
                    count = max(len(items), _as_count(block.get("total")) or 0)
    except Exception as exc:
        logger.info("picture_immich: count failed for %s %s: %s", kind, source_id, exc)
        count = None
    _count_store(cache_key, count)
    return 1 if count is None else count


def _pick_asset_any(
    library: dict[str, Any],
    album_ids: list[str],
    tag_ids: list[str],
    shapes: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """A photo from one of the chosen albums or tags. With more than one,
    the source is picked weighted by its photo count, so each photo is
    about equally likely; an empty source is skipped. For a fixed shape, a
    source with none of it is passed over like an empty one, and
    ``NoShapeMatchError`` is raised when no source tried gave a photo and at
    least one had photos of other shapes."""
    no_match = False
    sources = [("album", a) for a in album_ids] + [("tag", t) for t in tag_ids]
    if len(sources) > 1:
        weighted = [(s, _source_count(library, *s)) for s in sources]
        remaining = [(s, w) for s, w in weighted if w > 0] or [(s, 1) for s in sources]
    else:
        remaining = [(s, 1) for s in sources]
    for _ in range(min(_ANY_PICK_TRIES, len(remaining))):
        index = random.choices(range(len(remaining)), weights=[w for _, w in remaining])[0]  # noqa: S311
        (kind, source_id), _weight = remaining.pop(index)
        try:
            if kind == "album":
                asset = _pick_asset_album(library, source_id, shapes)
            else:
                asset = _pick_asset_tag(library, source_id, shapes)
        except NoShapeMatchError:
            no_match = True
            continue
        if asset is not None:
            return asset
    if no_match:
        raise NoShapeMatchError
    return None


def _pick_asset_every(
    library: dict[str, Any],
    album_ids: list[str],
    tag_ids: list[str],
    shapes: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """A photo in every chosen album that carries every chosen tag, or None
    when there is none. Raises ``SearchFailedError`` when Immich did not
    answer, so a library that is down is not reported as an empty overlap.

    Immich's search only returns photos owned by the API key's user, so in a
    shared album other members' photos are not found here."""
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not (base and key):
        raise SearchFailedError("library has no URL or API key")
    payload = _shaped_search(base, key, album_ids, tag_ids, shapes)
    if payload is None:
        raise SearchFailedError("search/random failed")
    return _picked(
        payload,
        retry=partial(_fetch_random_assets, base, key, album_ids, tag_ids, timeout=SPLIT_RETRY_TIMEOUT_S),
    )


def _pick_asset_collection(
    library: dict[str, Any],
    album_ids: list[str],
    tag_ids: list[str],
    match: str,
    shapes: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    if match == "all" and len(album_ids) + len(tag_ids) > 1:
        return _pick_asset_every(library, album_ids, tag_ids, shapes)
    return _pick_asset_any(library, album_ids, tag_ids, shapes)


# ----- Lineups items --------------------------------------------------
#
# The Lineups page and the lineup editor list the photos a cell draws from
# (``lineup_items``) and can pin the cell to one (``pinned_asset``). The list
# comes from a small cache in ``data_dir`` so a request never waits on Immich:
# a missing or stale entry is refreshed with a short time box, and what was
# fetched so far is kept, so a big album fills in over a few requests.

PIN_OPTION = "pinned_asset"
LINEUP_FETCH_BUDGET_S = 4.0  # most one request spends on Immich for a listing
LINEUP_CALL_TIMEOUT_S = 3.0  # one Immich call inside that budget
LINEUP_MAX_ITEMS = 1000  # a listing keeps at most this many photos
LINEUP_TTL_S = 3600  # a complete album/tag list is fresh for an hour
LINEUP_RANDOM_TTL_S = 900  # a random pool for fifteen minutes
LINEUP_PARTIAL_TTL_S = 15  # an unfinished list is resumed almost at once
LINEUP_RANDOM_POOL = 24
LINEUP_FILE_MAX_AGE_S = 3 * 86400
_ASSET_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")


def _lineup_data_dir(ctx: dict[str, Any] | None) -> Path:
    raw = (ctx or {}).get("data_dir")
    if raw:
        path = Path(str(raw))
        path.mkdir(parents=True, exist_ok=True)
        return path
    return _data_dir()


def _lineup_scopes(options: dict[str, Any], library_id: str) -> list[tuple[str, dict[str, Any]]]:
    """``(cache key, scope)`` for each source these options draw from. A
    scope's source is ``album``, ``tag``, ``search`` (every chosen album and
    tag at once), ``memory`` or ``random``. Albums and tags matched with
    Any are one scope each, listed and cached on their own."""
    mode = (options.get("mode") or "memory").strip()
    scopes: list[dict[str, Any]] = []
    if mode in COLLECTION_MODES:
        album_ids, tag_ids, match = _selection(options)
        if match == "all" and len(album_ids) + len(tag_ids) > 1:
            albums, tags = sorted(album_ids), sorted(tag_ids)
            scopes = [
                {
                    "source": "search",
                    "id": ",".join([*(f"a:{a}" for a in albums), *(f"t:{t}" for t in tags)]),
                    "filters": {"albumIds": albums, "tagIds": tags},
                }
            ]
        else:
            scopes = [{"source": "album", "id": a} for a in album_ids]
            scopes += [{"source": "tag", "id": t} for t in tag_ids]
    elif mode == "memory":
        scopes = [{"source": "memory", "id": datetime.now(tz=UTC).date().isoformat()}]
    if not scopes:
        scopes = [{"source": "random", "id": ""}]
    out = []
    for scope in scopes:
        # v2: items carry their shape, so older listings are read afresh.
        raw = f"v2|{library_id}|{scope['source']}|{scope['id']}"
        key = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
        out.append((key, scope))
    return out


def _scope_filters(scope: dict[str, Any]) -> dict[str, list[str]]:
    """The search filters (``albumIds`` / ``tagIds``) a scope stands for."""
    if scope["source"] == "search":
        return {k: v for k, v in scope["filters"].items() if v}
    if scope["source"] == "album":
        return {"albumIds": [scope["id"]]}
    if scope["source"] == "tag":
        return {"tagIds": [scope["id"]]}
    return {}


def _lineup_cache_path(data_dir: Path, key: str) -> Path:
    return data_dir / f"lineup_{key}.json"


def _lineup_read(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return None
    return raw


def _lineup_write(path: Path, entry: dict[str, Any]) -> None:
    try:
        tmp = path.with_suffix(f".{secrets.token_hex(3)}.tmp")
        tmp.write_text(json.dumps(entry), encoding="utf-8")
        tmp.replace(path)
        cutoff = time.time() - LINEUP_FILE_MAX_AGE_S
        for old in path.parent.glob("lineup_*.json"):
            if old != path and old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError as exc:
        logger.info("picture_immich: lineup cache not written: %s", exc)


def _lineup_entry_fresh(entry: dict[str, Any]) -> bool:
    ttl = (
        LINEUP_PARTIAL_TTL_S
        if entry.get("pending")
        else LINEUP_RANDOM_TTL_S
        if entry.get("source") == "random"
        else LINEUP_TTL_S
    )
    return time.time() - float(entry.get("ts") or 0) < ttl


def _day_of(stamp: Any) -> str:
    return stamp[:10] if isinstance(stamp, str) and len(stamp) >= 10 else ""


def _lineup_item(asset: dict[str, Any]) -> dict[str, str] | None:
    asset_id = asset.get("id")
    if not isinstance(asset_id, str) or not _ASSET_ID_RE.match(asset_id):
        return None
    name = asset.get("originalFileName")
    day = _day_of(asset.get("localDateTime") or asset.get("fileCreatedAt"))
    item = {"id": asset_id, "label": str(name or day or asset_id[:8])}
    # Kept so a frame's list can hold only the shape the frame is shown.
    shape = _asset_shape(asset)
    if shape:
        item["shape"] = shape
    return item


def _album_items_step(
    base: str, key: str, album_id: str, entry: dict[str, Any], deadline: float
) -> dict[str, Any]:
    """Continue listing an album's images, newest time bucket first, until
    the deadline. ``entry["pending"]`` holds the buckets still to read."""
    headers = _api_headers(key)
    quoted = urllib.parse.quote(album_id, safe="")
    if entry.get("pending") is None:
        buckets = fetch_json(
            f"{base}/api/timeline/buckets?albumId={quoted}",
            headers=headers,
            timeout=_call_timeout(deadline),
        )
        if not isinstance(buckets, list):
            raise ValueError("no timeline")
        pending = [
            b["timeBucket"]
            for b in buckets
            if isinstance(b, dict)
            and isinstance(b.get("timeBucket"), str)
            and not (isinstance(b.get("count"), int) and b["count"] <= 0)
        ]
        entry["pending"] = pending
        entry["total"] = sum(
            b["count"]
            for b in buckets
            if isinstance(b, dict)
            and isinstance(b.get("count"), int)
            and not isinstance(b.get("count"), bool)
        )
    items: list[dict[str, str]] = entry["items"]
    pending: list[str] = entry["pending"]
    while pending and len(items) < LINEUP_MAX_ITEMS and time.monotonic() < deadline:
        query = urllib.parse.urlencode({"albumId": album_id, "timeBucket": pending[0]})
        cols = fetch_json(
            f"{base}/api/timeline/bucket?{query}",
            headers=headers,
            timeout=_call_timeout(deadline),
        )
        pending.pop(0)
        if not isinstance(cols, dict) or not isinstance(cols.get("id"), list):
            continue
        n = len(cols["id"])
        is_image = cols.get("isImage") or [True] * n
        trashed = cols.get("isTrashed") or [False] * n
        created = cols.get("fileCreatedAt") or [""] * n
        ratios = cols.get("ratio") or [None] * n
        for asset_id, image, gone, when, ratio in zip(
            cols["id"], is_image, trashed, created, ratios, strict=False
        ):
            if image and not gone:
                size = {"width": ratio, "height": 1} if isinstance(ratio, (int, float)) else {}
                item = _lineup_item({"id": asset_id, "fileCreatedAt": when, **size})
                if item:
                    items.append(item)
    if len(items) >= LINEUP_MAX_ITEMS and (pending or len(items) > LINEUP_MAX_ITEMS):
        del items[LINEUP_MAX_ITEMS:]
        pending.clear()
        entry["capped"] = True
    elif not pending:
        # Every bucket read: the buckets' own count includes videos.
        entry["total"] = len(items)
    return entry


def _call_timeout(deadline: float) -> float:
    return max(0.5, min(LINEUP_CALL_TIMEOUT_S, deadline - time.monotonic()))


def _search_items_step(
    base: str, key: str, filters: dict[str, list[str]], entry: dict[str, Any], deadline: float
) -> dict[str, Any]:
    """List images matching search filters (a tag, or albums and tags
    together), a page of 250 at a time, until the deadline."""
    items: list[dict[str, str]] = entry["items"]
    page = int(entry.get("next_page") or 1)
    while page and len(items) < LINEUP_MAX_ITEMS and time.monotonic() < deadline:
        body = {**filters, "type": "IMAGE", "size": 250, "page": page}
        payload = _post_json(
            f"{base}/api/search/metadata",
            _api_headers(key),
            body,
            _call_timeout(deadline),
        )
        block = payload.get("assets") if isinstance(payload, dict) else None
        if not isinstance(block, dict):
            raise ValueError("no search result")
        for asset in block.get("items") or []:
            item = _lineup_item(asset) if isinstance(asset, dict) else None
            if item:
                items.append(item)
        total = block.get("total")
        if isinstance(total, int) and not isinstance(total, bool):
            entry["total"] = total
        nxt = block.get("nextPage")
        page = int(nxt) if isinstance(nxt, (str, int)) and str(nxt).isdigit() else 0
    entry["next_page"] = page
    entry["pending"] = [str(page)] if page and len(items) < LINEUP_MAX_ITEMS else []
    if len(items) >= LINEUP_MAX_ITEMS:
        del items[LINEUP_MAX_ITEMS:]
        entry["pending"] = []
    return entry


def _memory_items(base: str, key: str, deadline: float) -> list[dict[str, str]]:
    today = datetime.now(tz=UTC).date().isoformat()
    payload = fetch_json(
        f"{base}/api/memories?for={today}",
        headers=_api_headers(key),
        timeout=_call_timeout(deadline),
    )
    items: list[dict[str, str]] = []
    for memory in payload if isinstance(payload, list) else []:
        for asset in (memory.get("assets") if isinstance(memory, dict) else None) or []:
            item = _lineup_item(asset) if isinstance(asset, dict) else None
            if item and asset.get("type", "IMAGE") == "IMAGE":
                items.append(item)
    return items[:LINEUP_MAX_ITEMS]


def _random_items(
    base: str, key: str, deadline: float, filters: dict[str, list[str]] | None = None
) -> list[dict[str, str]]:
    body: dict[str, Any] = {"size": LINEUP_RANDOM_POOL, "type": "IMAGE", **(filters or {})}
    payload = _post_json(
        f"{base}/api/search/random", _api_headers(key), body, _call_timeout(deadline)
    )
    items = [_lineup_item(a) for a in payload if isinstance(a, dict)] if isinstance(payload, list) else []
    return [i for i in items if i]


def _lineup_listing(
    options: dict[str, Any], ctx: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The cached (or time-boxed refreshed) listing for these options:
    ``{"items": [{id, label}], "total": int, "library": id, ...}``, or None
    when the cell has no usable library. Several albums and tags matched
    with Any are listed one by one and merged, a photo in two of them
    listed once."""
    library_id = (options.get("library_id") or "").strip()
    if not library_id or not _LIBRARY_ID_RE.match(library_id):
        return None
    data_dir = _lineup_data_dir(ctx)
    library = _by_id(data_dir, library_id)
    if library is None:
        return None
    deadline = time.monotonic() + LINEUP_FETCH_BUDGET_S
    parts = [
        _scope_listing(data_dir, library, key_id, scope, deadline)
        for key_id, scope in _lineup_scopes(options, library_id)
    ]
    found = [p for p in parts if p is not None]
    if not found:
        return None
    if len(parts) == 1:
        return {**found[0], "library": library_id}
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for part in found:
        for item in part["items"]:
            if isinstance(item, dict) and item.get("id") and item["id"] not in seen:
                seen.add(item["id"])
                items.append(item)
    unfinished = any(p.get("pending") or p.get("capped") for p in found)
    total = (
        max(len(items), sum(int(p.get("total") or len(p["items"])) for p in found))
        if unfinished
        else len(items)
    )
    return {
        "items": items[:LINEUP_MAX_ITEMS],
        "total": total,
        "pending": ["more"] if any(p.get("pending") for p in found) else [],
        "source": "union",
        "library": library_id,
    }


def _scope_listing(
    data_dir: Path, library: dict[str, Any], key_id: str, scope: dict[str, Any], deadline: float
) -> dict[str, Any] | None:
    """One source's listing, from its cache entry or refreshed until the
    shared deadline. Past the deadline a source answers from its stale
    entry, or as still pending, and fills in on a later request."""
    path = _lineup_cache_path(data_dir, key_id)
    entry = _lineup_read(path)
    if entry is not None and _lineup_entry_fresh(entry):
        return entry
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not (base and key):
        return None
    if time.monotonic() >= deadline:
        return entry or {"items": [], "total": 0, "pending": ["later"]}
    # A stale entry is resumed (an unfinished album) or kept as the answer
    # when Immich is slow or down; a complete stale one is read afresh.
    working: dict[str, Any] = (
        entry
        if entry is not None and entry.get("pending")
        else {"items": [], "pending": None, "total": 0}
    )
    working["source"] = scope["source"]
    try:
        if scope["source"] == "album":
            working = _album_items_step(base, key, scope["id"], working, deadline)
        elif scope["source"] in ("tag", "search"):
            if working.get("pending") is None:
                working["pending"] = []
            working = _search_items_step(base, key, _scope_filters(scope), working, deadline)
        elif scope["source"] == "memory":
            working["items"] = _memory_items(base, key, deadline)
            working["pending"] = []
            working["total"] = len(working["items"])
        if scope["source"] == "random" or (
            scope["source"] == "memory" and not working["items"]
        ):
            # Today's memory is empty, so ``fetch`` falls back to a random photo.
            working["source"] = "random"
            working["items"] = _random_items(base, key, deadline)
            working["pending"] = []
            working["total"] = _library_total(base, key, deadline) or len(working["items"])
    except Exception as exc:
        logger.info("picture_immich: lineup listing failed (%s): %s", scope["source"], exc)
        if entry is not None:
            return entry
        if not working["items"]:
            # No timeline / search API (an old server): list a random pool.
            try:
                working["items"] = _random_items(
                    base,
                    key,
                    time.monotonic() + LINEUP_CALL_TIMEOUT_S,
                    _scope_filters(scope),
                )
            except Exception:
                working["items"] = []
            working["pending"] = []
            working["total"] = len(working["items"])
            if not working["items"]:
                return {"items": [], "total": 0, "pending": []}
    if not working.get("total"):
        working["total"] = len(working["items"])
    working["ts"] = time.time()
    _lineup_write(path, working)
    return working


def _library_total(base: str, key: str, deadline: float) -> int:
    """Images in the whole library (``GET /api/assets/statistics``), or 0."""
    try:
        stats = fetch_json(
            f"{base}/api/assets/statistics",
            headers=_api_headers(key),
            timeout=_call_timeout(deadline),
        )
    except Exception:
        return 0
    n = stats.get("images") if isinstance(stats, dict) else None
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0


def lineup_items(
    options: dict[str, Any], *, ctx: dict[str, Any] | None = None
) -> list[dict[str, str]]:
    """The photos this cell draws from, for the Lineups arrows and the lineup
    editor: ``[{"key": asset id, "label", "thumb"}]``. An album, a tag and
    today's memory are listed in full (an album or tag stops at
    ``LINEUP_MAX_ITEMS``); a random library lists the pool of random photos
    last drawn. Read from a cache, with at most ``LINEUP_FETCH_BUDGET_S`` spent
    on Immich to fill it."""
    listing = _lineup_listing(options, ctx)
    if listing is None:
        return []
    shown, _total = _frame_listing(listing, options, ctx)
    safe_library = urllib.parse.quote(listing["library"], safe="")
    return [
        {
            "key": item["id"],
            "label": item["label"],
            "thumb": (
                f"/plugins/picture_immich/image/{safe_library}/"
                f"{urllib.parse.quote(item['id'], safe='')}?thumb=1"
            ),
        }
        for item in shown
        if isinstance(item, dict) and item.get("id")
    ]


def lineup_item_count(
    options: dict[str, Any], *, ctx: dict[str, Any] | None = None
) -> int | None:
    """How many photos the cell draws from (an album's or tag's real count;
    the library's image total for a random cell), or None when unknown."""
    listing = _lineup_listing(options, ctx)
    if listing is None:
        return None
    _shown, n = _frame_listing(listing, options, ctx)
    return n or None


def _frame_listing(
    listing: dict[str, Any], options: dict[str, Any], ctx: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], int]:
    """``(the listed photos this frame is shown, how many it draws from)``:
    the same orientation as a render (``_wanted_shapes`` with this frame's
    cell size), all of them when none have the shape. A list cut short (a
    big album, a random pool) scales its total by the share that fits."""
    items = [i for i in listing["items"] if isinstance(i, dict) and i.get("id")]
    total = listing.get("total")
    total = max(len(items), total if isinstance(total, int) else 0)
    shown = _prefer_shape(items, _wanted_shapes(options, ctx or {}), lambda i: i.get("shape"))
    if len(shown) == len(items) or not items:
        return shown, total
    complete = len(items) >= total
    return shown, len(shown) if complete else round(total * len(shown) / len(items))


def _pinned_asset(
    library: dict[str, Any], asset_id: str, *, held: bool = False
) -> dict[str, Any] | None:
    """The photo a cell is pinned to, from its detail record (date, place and
    type in one call), or None when it is gone or not a usable image."""
    base = library.get("url", "").rstrip("/")
    key = _unwrap_token(library.get("api_key_secret", ""))
    if not (base and key and isinstance(asset_id, str) and _ASSET_ID_RE.fullmatch(asset_id)):
        return None
    if held:
        asset = _detail_asset(base, key, asset_id, held=True)
    else:
        asset = _detail_asset(base, key, asset_id)
    if not asset or asset.get("id") != asset_id or asset.get("isTrashed"):
        return None
    if str(asset.get("type") or "IMAGE").upper() != "IMAGE":
        return None
    return _render_pick(asset, [])


# ----- one random photo per local day ---------------------------------


def _daily_window(now: datetime, at: str) -> tuple[str, float]:
    """Compare instants so a repeated hour never turns the day back. A
    missing wall time moves forward by the gap. Tomorrow is a calendar day
    away, which need not be 24 hours."""
    hour, minute = map(int, at.split(":"))
    boundary = now.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    if now.timestamp() < boundary.timestamp():
        return (now.date() - timedelta(days=1)).isoformat(), boundary.timestamp()
    return now.date().isoformat(), (boundary + timedelta(days=1)).timestamp()


@contextlib.contextmanager
def _daily_lock(path: Path) -> Iterator[None]:
    """Serialize just this selection across render threads and workers.
    The lock stays on a separate file when the record is replaced."""
    with path.with_suffix(".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _daily_read(path: Path) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _daily_draw(
    library: dict[str, Any],
    draw: Callable[[], dict[str, Any] | None],
    avoid: frozenset[str],
    multiple_sources: bool,
) -> dict[str, Any] | None:
    """Prefer another image in the already filtered pool. A timeline entry
    only carries an id and a ratio, so get its caption from the detail."""

    def valid(pick: dict[str, Any]) -> bool:
        asset_id = pick.get("asset_id")
        return bool(
            pick.get("is_image", True)
            and isinstance(asset_id, str)
            and _ASSET_ID_RE.fullmatch(asset_id)
        )

    asset = draw()
    if not asset:
        return None
    fallback = asset if valid(asset) else None
    if fallback and asset["asset_id"] not in avoid and not _missing_decoder(asset):
        return asset
    pool = asset.get("candidates", [])
    for other in pool:
        alt = _render_pick(other, pool, retry=asset.get("retry"))
        if not valid(alt) or alt["asset_id"] in avoid:
            continue
        if alt["mime"]:
            if _HEIF_AVAILABLE or _is_browser_friendly(alt["mime"]):
                return alt
            continue
        # Limit optional detail reads even on a very large album.
        detail = _pinned_asset(library, alt["asset_id"], held=True)
        if detail and not _missing_decoder(detail):
            detail.update(
                candidates=pool, retry=asset.get("retry"), shape=alt["shape"] or detail["shape"]
            )
            return detail
        break
    # Only retry when another source, batch or time bucket is available.
    # A one-photo album repeats without a second search.
    if multiple_sources or asset.get("retry"):
        with contextlib.suppress(NoShapeMatchError, SearchFailedError):
            alternate = draw()
            if alternate and valid(alternate) and not _missing_decoder(alternate):
                return alternate
    return fallback


def _daily_pick(
    library: dict[str, Any],
    options: dict[str, Any],
    ctx: dict[str, Any],
    draw: Callable[[], dict[str, Any] | None],
    at: str,
) -> tuple[dict[str, Any] | None, float]:
    zone = app_timezone()
    orientation = str(options.get("orientation") or "any").strip().lower()
    size = _frame_size(ctx)
    split = orientation == "splitview"
    # Ignore presentation options. Rebuild the URLs and captions for this
    # render, and never persist the source pool, a retry callback or a key.
    shapes = _wanted_shapes(options, ctx)
    sources = sorted(key for key, _ in _lineup_scopes(options, library["id"]))
    scope = [
        library["id"],
        library.get("url"),
        ctx.get("target_device_id") or "",
        sources,
        orientation,
        sorted(shapes or ()),
        _shape_of(*size) if split else None,
        str(zone),
        at,
    ]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:24]
    path = _data_dir() / f"daily_{key}.json"
    # Native Screen renders through /_test/render with preview and settled
    # both true. An editor preview may read today's pick but never set it.
    save = ctx.get("settled", not ctx.get("preview")) and not options.get(PIN_OPTION)
    with contextlib.ExitStack() as stack:
        # Cached renders can check their photos in parallel. On a miss,
        # read again under the lock in case another worker picked first.
        locked = False
        checked = None
        while True:
            day, next_change = _daily_window(datetime.now(zone), at)
            record = _daily_read(path)
            previous = record.get("asset_id")
            mate = record.get("mate")
            if record.get("day") == day and previous and previous != checked:
                checked = previous
                held = _pinned_asset(library, previous, held=True)
                if (
                    held
                    and isinstance(shapes, StrictShapes)
                    and held["shape"]
                    and held["shape"] not in shapes
                ):
                    held = None
                if held and not _missing_decoder(held):
                    if (
                        split
                        and mate
                        and mate != previous
                        and (partner := _pinned_asset(library, mate, held=True))
                    ):
                        # Reuse the detail we just fetched for the second crop.
                        held["candidates"] = [partner["source"]]
                        held["pair"] = ("row" if size[0] > size[1] else "column", mate)
                    return held, next_change
            if locked or not save:
                break
            try:
                stack.enter_context(_daily_lock(path))
                locked = True
            except OSError as exc:
                logger.info("picture_immich: daily lock unavailable: %s", exc)
                break
        avoid = frozenset(i for i in (previous, mate) if isinstance(i, str))
        asset = _daily_draw(library, draw, avoid, len(sources) > 1)
        if not asset or _missing_decoder(asset):
            return asset, next_change
        pair = _split_pair(asset, size, avoid) if split else None
        asset["pair"] = pair
        if locked:
            entry = {"day": day, "asset_id": asset["asset_id"], "mate": pair[1] if pair else None}
            tmp = path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(entry), encoding="utf-8")
                tmp.replace(path)
            except OSError as exc:
                logger.info("picture_immich: daily selection not saved: %s", exc)
        return asset, next_change


# ----- plugin contract ------------------------------------------------


def _choice_label(
    text: str, library: dict[str, Any], libraries: list[dict[str, Any]], suffix: str = ", {}"
) -> str:
    """A picker label, naming the library only when there is more than one
    to tell apart."""
    if len(libraries) < 2:
        return text
    sep = "" if suffix.startswith(",") else " "
    return f"{text}{sep}{suffix.format(library.get('name') or library['id'])}"



def choices(name: str) -> list[dict[str, Any]]:
    """Cell-editor populates dropdowns from this. ``name`` is the
    ``choices_from`` value declared in plugin.json."""
    data_dir = _data_dir()
    if name == "libraries":
        libraries = _load_libraries(data_dir)
        if not libraries:
            return [
                {"value": "", "label": "Add an Immich library under Widgets → Immich", "note": True}
            ]
        return [
            {"value": lib["id"], "label": lib.get("name") or lib["id"]}
            for lib in libraries
        ]
    if name == "albums":
        # The cell-editor doesn't know which library is selected at
        # choices() time, so we collapse across every configured
        # library. With more than one, each option is labelled
        # "<album>, <library>" so they don't collide.
        out: list[dict[str, Any]] = []
        libraries = _load_libraries(data_dir)
        for lib in libraries:
            albums = sorted(_list_albums(lib), key=lambda a: str(a["name"]).casefold())
            for album in albums:
                out.append(
                    {
                        "value": album["id"],
                        "label": _choice_label(album["name"], lib, libraries),
                    }
                )
        if not out:
            return [{"value": "", "label": "No albums; check the library connection.", "note": True}]
        return out
    if name == "tags":
        # Same cross-library collapse and labels as albums. A library
        # whose key lacks ``tag.read`` contributes an empty-value hint
        # row instead of silently contributing nothing.
        tags_out: list[dict[str, Any]] = []
        hints: list[dict[str, Any]] = []
        libraries = _load_libraries(data_dir)
        for lib in libraries:
            tags, hint = _list_tags(lib)
            if hint:
                hints.append({"value": "", "label": _choice_label(hint, lib, libraries, "({})")})
            for tag in tags:
                tags_out.append(
                    {"value": tag["id"], "label": _choice_label(tag["name"], lib, libraries)}
                )
        if not tags_out and not hints:
            return [
                {
                    "value": "",
                    "label": "No tags; tag photos in Immich, or check the library connection.",
                    "note": True,
                }
            ]
        return hints + tags_out
    return []


def fetch(
    options: dict[str, Any], settings: dict[str, Any], *, ctx: dict[str, Any]
) -> dict[str, Any]:
    """Return a state dict the client renders against."""
    del settings
    library_id = (options.get("library_id") or "").strip()
    if not library_id:
        return {"error": "Pick a library in the cell editor."}
    library = _by_id(_data_dir(), library_id)
    if library is None:
        return {"error": f"Library {library_id!r} no longer exists."}

    mode = (options.get("mode") or "memory").strip()
    shapes = _wanted_shapes(options, ctx)
    asset: dict[str, Any] | None = None
    # A cell pinned from Lineups shows that photo and nothing else: no pick,
    # no history. A photo that is gone falls back to the cell's own mode.
    pinned = str(options.get(PIN_OPTION) or "").strip()
    if pinned:
        asset = _pinned_asset(library, pinned)
    is_pinned = asset is not None
    next_change = None
    try:
        if asset is not None:
            pass  # pinned: nothing to pick
        elif mode == "random" or mode in COLLECTION_MODES:
            every = False
            if mode == "random":
                draw = partial(_pick_asset_random, library, shapes)
            else:
                album_ids, tag_ids, match = _selection(options)
                if not (album_ids or tag_ids):
                    return {"error": "Pick an album or a tag in the cell editor."}
                every = match == "all" and len(album_ids) + len(tag_ids) > 1
                draw = partial(_pick_asset_collection, library, album_ids, tag_ids, match, shapes)
            try:
                # Lineups arrows request an independent draw, never a new daily pick.
                browsing = "_draw" in options or "_browse" in options
                if options.get("daily") is True and not browsing:
                    at = str(options.get("daily_at") or "08:00").strip()
                    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
                        return {"error": "Enter Change at as a 24-hour time (HH:MM)."}
                    asset, next_change = _daily_pick(library, options, ctx, draw, at)
                else:
                    asset = draw()
            except SearchFailedError:
                return {
                    "error": "Immich did not answer the search for photos in every "
                    "chosen album and tag. Check the library connection."
                }
            if asset is None and every:
                return {
                    "error": "No photo of yours is in every chosen album with every "
                    "chosen tag. Set Match to Any album or tag, or choose fewer. "
                    "Every only finds photos owned by the API key's user, so other "
                    "members' photos in a shared album don't count."
                }
        else:
            # ``memory`` (default). Falls back to ``random`` when the
            # library has no memory for today, so the cell still paints
            # something useful rather than an empty error tile.
            asset = _pick_asset_memory(library, shapes) or _pick_asset_random(library, shapes)
    except NoShapeMatchError:
        # A fixed Portrait, Landscape or Square never shows another shape.
        shape = next(iter(shapes or ()), "matching")
        where = "the chosen albums and tags" if mode in COLLECTION_MODES else "this library"
        return {
            "error": f"No {shape} photos found in {where}. Choose another "
            "Orientation, or photos of that shape."
        }

    if asset is None or not asset.get("asset_id"):
        return {"error": "Immich returned no asset. Check the library connection."}

    # Friendlier error when the chosen asset is HEIC and the host
    # doesn't have ``pillow-heif`` installed. Better to surface
    # "install pillow-heif" than paint a blank tile.
    if _missing_decoder(asset):
        return {
            "error": (
                "This asset is HEIC and the Tesserae host has no HEIF decoder. "
                "Run `pip install pillow-heif` inside the Tesserae environment, "
                "or pick an album with JPEG / PNG photos."
            ),
        }

    # Plain-string URL rather than ``url_for``: ``fetch()`` runs in the
    # composer's background context, which has no Flask request, so a
    # ``url_for`` call there raises "Unable to build URLs outside an
    # active request without 'SERVER_NAME' configured". The route shape
    # is stable inside this plugin, so a hand-built path is safe.
    caption_format = (options.get("caption_format") or "").strip()
    caption = (
        _format_caption(
            caption_format,
            _caption_values(
                taken_at=asset.get("taken_at"),
                place=asset.get("place"),
                library_name=library.get("name") or library_id,
                memory_year=asset.get("memory_year"),
            ),
        )
        if caption_format
        else None
    )
    full = options.get("resolution") == "full"
    pair = {}
    pane = None
    mate_id = None
    if not is_pinned and str(options.get("orientation") or "").strip().lower() == "splitview":
        size = _frame_size(ctx)
        split = asset.get("pair") if next_change is not None else _split_pair(asset, size)
        if split:
            layout, mate_id = split
            value = options.get("pair_gap")
            try:
                gap = min(100, max(0, float(2 if value is None else value)))
            except (TypeError, ValueError, OverflowError):
                gap = 0
            w, h = size
            axis = w if layout == "row" else h
            # Match the rendered gap cap and round up for fractional panes.
            pane_edge = math.ceil((axis - min(gap, axis / 2)) / 2)
            pane = (pane_edge, h) if layout == "row" else (w, pane_edge)
            pair = {
                "pair_layout": layout,
                "pair_gap": gap,
                "pair_primary_url": _image_url(library_id, asset["asset_id"], pane, full),
                "pair_mate_url": _image_url(library_id, mate_id, pane, full),
            }
    framing = {}
    if options.get("scale") == "fill" and options.get("keep_faces") is True:
        pane = pane or _frame_size(ctx)
        if crop := _framing(library, asset.get("source") or {}, pane):
            framing["crop"] = crop
        if mate_id:
            mate = next(
                (
                    item
                    for item in (asset.get("candidates") or [])
                    if isinstance(item, dict) and item.get("id") == mate_id
                ),
                {"id": mate_id},
            )
            if crop := _framing(library, mate, pane):
                framing["mate_crop"] = crop
    return {
        "library_name": library.get("name") or library_id,
        "asset_id": asset["asset_id"],
        "taken_at": asset.get("taken_at"),
        "memory_year": asset.get("memory_year"),
        "location": asset.get("location"),
        "caption": caption,
        "image_url": _image_url(library_id, asset["asset_id"], _size(ctx, "cell"), full),
        "scale": options.get("scale") or "fit",
        "show_caption": bool(options.get("show_caption", True)),
        "mode": mode,
        **({"next_change_at": next_change} if next_change is not None else {}),
        **pair,
        **framing,
    }


# ----- optional Fill positioning --------------------------------------


def _face_crop(faces: Any, size: tuple[int, int]) -> dict[str, Any] | None:
    """Return a CSS crop, never the individual face records. Immich reports
    each box in its own upright image dimensions, which may be preview-sized."""
    if not isinstance(faces, list) or min(size) <= 0:
        return None
    aspect = None
    left, top, right, bottom, head = 1.0, 1.0, 0.0, 0.0, 1.0
    for face in faces:
        if not isinstance(face, dict):
            continue
        values = [
            face.get(k)
            for k in (
                "imageWidth",
                "imageHeight",
                "boundingBoxX1",
                "boundingBoxY1",
                "boundingBoxX2",
                "boundingBoxY2",
            )
        ]
        if not all(type(v) is int and -(2**31) <= v < 2**31 for v in values):
            continue
        w, h, x1, y1, x2, y2 = values
        x1, y1, x2, y2 = max(0, x1), max(0, y1), min(w, x2), min(h, y2)
        if x1 >= x2 or y1 >= y2:
            continue
        if aspect is not None and abs((w / h) / aspect - 1) > 0.01:
            return None
        aspect = w / h
        left, right = min(left, x1 / w), max(right, x2 / w)
        top, bottom = min(top, y1 / h), max(bottom, y2 / h)
        head = min(head, max(0, y1 - 0.4 * (y2 - y1)) / h)
    if aspect is None:
        return None

    frame = size[0] / size[1]
    width, height = min(1, frame / aspect), min(1, aspect / frame)
    # Allow two normalised edges whose difference rounds just above the span.
    if right - left > width + 1e-9 or bottom - top > height + 1e-9:
        return {"aspect": aspect, "frame": frame, "fit": True}

    def position(start: float, end: float, span: float, aim: float, margin: float) -> float:
        # CSS percentages are relative to the overflow. Keep the lowest
        # face in view even if that leaves less room above the highest.
        if span >= 1:
            return 50.0
        ideal = (start + end) / 2 - aim * span
        origin = max(0, end - span, min(1 - span, margin, ideal))
        return min(100.0, 100 * origin / (1 - span))

    return {
        "aspect": aspect,
        "frame": frame,
        "x": position(left, right, width, 0.5, left),
        "y": position(top, bottom, height, 0.4, head),
    }


def _framing(
    library: dict[str, Any], photo: dict[str, Any], size: tuple[int, int]
) -> dict[str, Any] | None:
    """One optional, bounded read for the chosen image. An album timeline
    mate can need an asset detail first to check for edits."""
    asset_id = photo.get("id")
    if min(size) <= 0 or not isinstance(asset_id, str) or not _ASSET_ID_RE.fullmatch(asset_id):
        return None
    try:
        base = urllib.parse.urlsplit(library["url"])
        key = _unwrap_token(library.get("api_key_secret", ""))
        if (
            not key
            or not base.hostname
            or base.username is not None
            or base.scheme not in ("http", "https")
        ):
            return None
        # Never follow a redirect with the library's key. Both optional
        # requests go only to this saved server, with no retries.
        connection = (
            http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
        )
        host = base.hostname

        def read(path: str) -> Any:
            with contextlib.closing(connection(host, base.port, timeout=1)) as client:
                client.request("GET", base.path.rstrip("/") + path, headers=_api_headers(key))
                with client.getresponse() as response:
                    if response.status != 200:
                        return None
                    body = response.read(FRAMING_MAX_BYTES + 1)
                    return json.loads(body) if len(body) <= FRAMING_MAX_BYTES else None

        if "isEdited" not in photo and "originalMimeType" not in photo:
            photo = read(f"/api/assets/{asset_id}")
            if not isinstance(photo, dict) or photo.get("id") != asset_id:
                return None
        # /faces applies Immich edits. The widget asks for the unedited
        # image, so even a same-aspect flip could put faces on the wrong side.
        if photo.get("isEdited") or photo.get("isTrashed") or photo.get("type", "IMAGE") != "IMAGE":
            return None
        w, h = photo.get("width"), photo.get("height")
        if _shape_of(w, h) and w * size[1] == h * size[0]:
            return None  # Fill has nothing to crop.
        return _face_crop(read(f"/api/faces?id={asset_id}"), size)
    except Exception as exc:
        logger.debug("picture_immich: face framing unavailable (%s)", type(exc).__name__)
        return None


# ----- admin blueprint ------------------------------------------------


def blueprint() -> Blueprint:
    bp = Blueprint("picture_immich_admin", __name__, template_folder="templates")

    @bp.get("/")
    def index() -> str:
        data_dir = _data_dir()
        libraries = [_public_view(lib) for lib in _load_libraries(data_dir)]
        return render_template("picture_immich/index.html", libraries=libraries)

    @bp.get("/libraries/new")
    def new_library() -> str:
        return render_template(
            "picture_immich/library.html",
            library=None,
            mode="new",
            test_result=None,
        )

    @bp.post("/libraries")
    def create_library() -> Response:
        data_dir = _data_dir()
        name = (request.form.get("name") or "").strip()
        url = (request.form.get("url") or "").strip().rstrip("/")
        api_key = (request.form.get("api_key") or "").strip()
        if not name or not url or not api_key:
            flash("Name, URL, and API key are all required.", "warn")
            return redirect(url_for("picture_immich_admin.new_library"))
        libraries = _load_libraries(data_dir)
        libraries.append(
            {
                "id": _new_id(libraries),
                "name": name,
                "url": url,
                "api_key_secret": _wrap_token(api_key),
            }
        )
        _save_libraries(data_dir, libraries)
        flash(f"Added Immich library {name!r}.", "ok")
        return redirect(url_for("picture_immich_admin.index"))

    @bp.get("/libraries/<library_id>")
    def show_library(library_id: str) -> str | Response:
        if not _LIBRARY_ID_RE.match(library_id):
            abort(404)
        library = _by_id(_data_dir(), library_id)
        if library is None:
            abort(404)
        return render_template(
            "picture_immich/library.html",
            library=_public_view(library),
            mode="edit",
            test_result=None,
        )

    @bp.post("/libraries/<library_id>")
    def update_library(library_id: str) -> Response:
        if not _LIBRARY_ID_RE.match(library_id):
            abort(404)
        data_dir = _data_dir()
        libraries = _load_libraries(data_dir)
        target = next((lib for lib in libraries if lib["id"] == library_id), None)
        if target is None:
            abort(404)
        name = (request.form.get("name") or "").strip()
        url = (request.form.get("url") or "").strip().rstrip("/")
        api_key = (request.form.get("api_key") or "").strip()
        if not name or not url:
            flash("Name and URL are required.", "warn")
            return redirect(
                url_for("picture_immich_admin.show_library", library_id=library_id)
            )
        target["name"] = name
        target["url"] = url
        # Empty ``api_key`` field on edit means "leave as-is"; the
        # field is rendered as a password input with no displayed
        # value, so the user only types when they want to rotate.
        if api_key:
            target["api_key_secret"] = _wrap_token(api_key)
        _save_libraries(data_dir, libraries)
        flash(f"Updated {name!r}.", "ok")
        return redirect(url_for("picture_immich_admin.index"))

    @bp.post("/libraries/<library_id>/delete")
    def delete_library(library_id: str) -> Response:
        if not _LIBRARY_ID_RE.match(library_id):
            abort(404)
        data_dir = _data_dir()
        libraries = _load_libraries(data_dir)
        new_libraries = [lib for lib in libraries if lib["id"] != library_id]
        if len(new_libraries) == len(libraries):
            abort(404)
        _save_libraries(data_dir, new_libraries)
        flash("Library removed.", "ok")
        return redirect(url_for("picture_immich_admin.index"))

    @bp.post("/libraries/<library_id>/test")
    def test_library(library_id: str) -> str | Response:
        if not _LIBRARY_ID_RE.match(library_id):
            abort(404)
        library = _by_id(_data_dir(), library_id)
        if library is None:
            abort(404)
        ok, msg = _ping(
            library["url"], _unwrap_token(library.get("api_key_secret", ""))
        )
        return render_template(
            "picture_immich/library.html",
            library=_public_view(library),
            mode="edit",
            test_result={"ok": ok, "message": msg},
        )

    @bp.get("/image/<library_id>/<asset_id>")
    def serve_image(library_id: str, asset_id: str) -> Response:
        """Proxy Immich's preview endpoint with the stored API key,
        so the panel client never sees it. Cached by Tesserae's
        outer render cache; we ourselves never cache the bytes."""
        if not _LIBRARY_ID_RE.match(library_id):
            abort(404)
        library = _by_id(_data_dir(), library_id)
        if library is None:
            abort(404)
        key = _unwrap_token(library.get("api_key_secret", ""))
        base = library.get("url", "").rstrip("/")
        if not (key and base):
            abort(404)
        safe_asset = urllib.parse.quote(asset_id, safe="")
        # Cascade: try Immich's transcoded thumbnail variants first
        # (already JPEG, sized for display, cheap on both ends);
        # only fall back to /original + local Pillow transcode when
        # the derivative hasn't been generated yet. Tested against
        # Immich OpenAPI 3.0.0-rc.2.
        target = _target_size(request.args.get("w"), request.args.get("h"))
        # ``?thumb=1`` (the Lineups previews): Immich's small thumbnail first,
        # never read just to be scaled up, and cacheable by the browser.
        thumb = request.args.get("thumb") == "1"
        cascade: tuple[str, ...] = (
            ("/api/assets/{asset_id}/thumbnail?size=thumbnail", IMMICH_THUMB_CASCADE[0])
            if thumb
            else IMMICH_THUMB_CASCADE
        )
        if thumb:
            target = None
        full = request.args.get("full") == "1" and not thumb
        cascade = (IMMICH_ORIGINAL, *cascade) if full else (*cascade, IMMICH_ORIGINAL)
        raw_bytes: bytes | None = None
        raw_ct: str | None = None
        for tmpl in cascade:
            if full and tmpl == IMMICH_ORIGINAL:
                # An original this host can't draw (a RAW file, one past
                # Pillow's pixel limit) or one too big to hold in memory is
                # skipped, and the previews below are tried as in Standard.
                original = _read_original(
                    base, safe_asset, key, asset_id, max_bytes=FULL_ORIGINAL_MAX_BYTES
                )
                if original is not None and _decodable(original[0]):
                    raw_bytes, raw_ct = original
                    break
                continue
            url = f"{base}{tmpl.format(asset_id=safe_asset)}"
            req = urllib.request.Request(url, headers=_api_headers(key))
            try:
                with urllib.request.urlopen(req, timeout=PROXY_TIMEOUT_S) as upstream:
                    candidate = upstream.read()
                    candidate_ct = upstream.headers.get("Content-Type") or "image/jpeg"
                if (
                    target is not None
                    and not full
                    and tmpl != IMMICH_ORIGINAL
                    and not _covers(candidate, target)
                ):
                    # Too small for this cell: keep it as the fallback and
                    # read the original instead.
                    raw_bytes, raw_ct = candidate, candidate_ct
                    original = _read_original(base, safe_asset, key, asset_id)
                    if original is not None and _decodable(original[0]):
                        raw_bytes, raw_ct = original
                    break
                raw_bytes, raw_ct = candidate, candidate_ct
                break
            except urllib.error.HTTPError as exc:
                # 404 "Asset media not found" means the derivative
                # hasn't been generated yet; move to the next rung.
                # 400 / 401 / 403 are terminal: stop the cascade
                # and surface 502 below.
                if exc.code != 404:
                    logger.info(
                        "picture_immich: proxy fetch %s for %s: HTTP %s",
                        url,
                        asset_id,
                        exc.code,
                    )
                    break
            except (urllib.error.URLError, OSError) as exc:
                logger.info(
                    "picture_immich: proxy fetch failed for %s/%s: %s",
                    library_id,
                    asset_id,
                    exc,
                )
                abort(502)

        if raw_bytes is None:
            abort(502)

        if target is not None:
            body, content_type = _cover_jpeg(raw_bytes, raw_ct or "image/jpeg", target)
        elif thumb:
            body, content_type = _downscale_jpeg(
                raw_bytes, raw_ct or "image/jpeg", edge=THUMB_MAX_EDGE_PX
            )
        elif full:
            body, content_type = _downscale_jpeg(
                raw_bytes,
                raw_ct or "image/jpeg",
                edge=PROXY_FULL_MAX_EDGE_PX,
                quality=PROXY_FULL_JPEG_QUALITY,
            )
        else:
            body, content_type = _downscale_jpeg(raw_bytes, raw_ct or "image/jpeg")
        resp = Response(body, mimetype=content_type)
        if thumb:
            resp.headers["Cache-Control"] = "private, max-age=3600"
            return resp
        # The widget cell already has its own server-side render
        # cache; tell the browser this URL is fresh per request so
        # we don't have to bust query strings on update.
        resp.headers["Cache-Control"] = "no-store"
        return resp

    return bp


# ----- proxy helpers --------------------------------------------------


def _image_url(library_id: str, asset_id: str, size: tuple[int, int], full: bool) -> str:
    safe_library = urllib.parse.quote(library_id, safe="")
    safe_asset = urllib.parse.quote(asset_id, safe="")
    w, h = size
    query = {"w": w, "h": h} if w > 0 and h > 0 else {}
    if full:
        query["full"] = 1
    suffix = f"?{urllib.parse.urlencode(query)}" if query else ""
    return f"/plugins/picture_immich/image/{safe_library}/{safe_asset}{suffix}"


def _target_size(raw_w: str | None, raw_h: str | None) -> tuple[int, int] | None:
    try:
        w, h = int(raw_w or 0), int(raw_h or 0)
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return min(w, CELL_MAX_EDGE_PX), min(h, CELL_MAX_EDGE_PX)


def _cover_scale(size: tuple[int, int], target: tuple[int, int]) -> float:
    """Scale at which an image of ``size`` just covers ``target``."""
    return max(target[0] / max(1, size[0]), target[1] / max(1, size[1]))


def _covers(raw: bytes, target: tuple[int, int]) -> bool:
    """Whether the image in ``raw`` is big enough to cover ``target`` (a
    couple of percent short is fine), judged from its header alone."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            size = im.size
            orientation = im.getexif().get(0x0112)
    except (UnidentifiedImageError, OSError, ValueError):
        return True
    if orientation in (5, 6, 7, 8):
        size = (size[1], size[0])
    return _cover_scale(size, target) <= 1.02


def _decodable(raw: bytes) -> bool:
    """Whether Pillow can open ``raw`` at all, judged from its header: False
    for a format it doesn't know (most RAW files) and for an image past its
    pixel limit, which it refuses as a decompression bomb."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as im:
                return im.size[0] > 0 and im.size[1] > 0
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        return False


def _read_original(
    base: str, safe_asset: str, key: str, asset_id: str, *, max_bytes: int | None = None
) -> tuple[bytes, str] | None:
    """The asset's original file, or None when it can't be read. With
    ``max_bytes``, None too for a file larger than that, without holding
    more than ``max_bytes`` of it."""
    url = f"{base}{IMMICH_ORIGINAL.format(asset_id=safe_asset)}"
    req = urllib.request.Request(url, headers=_api_headers(key))
    try:
        with urllib.request.urlopen(req, timeout=PROXY_TIMEOUT_S) as upstream:
            content_type = upstream.headers.get("Content-Type") or "image/jpeg"
            if max_bytes is None:
                return upstream.read(), content_type
            declared = upstream.headers.get("Content-Length") or ""
            if declared.isdigit() and int(declared) > max_bytes:
                logger.info("picture_immich: original of %s is over the size limit", asset_id)
                return None
            body = upstream.read(max_bytes + 1)
            if len(body) > max_bytes:
                logger.info("picture_immich: original of %s is over the size limit", asset_id)
                return None
            return body, content_type
    except (urllib.error.URLError, OSError) as exc:
        logger.info("picture_immich: original fetch failed for %s: %s", asset_id, exc)
        return None


def _cover_jpeg(
    raw: bytes, content_type: str, target: tuple[int, int]
) -> tuple[bytes, str]:
    """Like :func:`_downscale_jpeg`, but sized to just cover the cell (never
    enlarged), so the panel's renderer has every pixel it can show and no
    more."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im) or im
            scale = _cover_scale(im.size, target)
            if scale < 1:
                size = (
                    max(1, round(im.size[0] * scale)),
                    max(1, round(im.size[1] * scale)),
                )
                im = im.resize(size, Image.Resampling.LANCZOS)
            if im.mode not in {"RGB", "L"}:
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=CELL_JPEG_QUALITY, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        logger.info(
            "picture_immich: Pillow can't decode (%s); passing original bytes through",
            type(exc).__name__,
        )
        return raw, content_type or "application/octet-stream"


def _downscale_jpeg(
    raw: bytes,
    content_type: str,
    edge: int = PROXY_MAX_EDGE_PX,
    *,
    quality: int = PROXY_JPEG_QUALITY,
) -> tuple[bytes, str]:
    """Open with Pillow, resize the long edge down to ``edge``,
    re-encode as JPEG. On any decode failure (HEIC without pillow-heif
    installed, exotic formats, truncated bytes), pass the bytes
    through unchanged so a half-working cell beats a 502 tile."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im) or im
            im.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            if im.mode not in {"RGB", "L"}:
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        logger.info(
            "picture_immich: Pillow can't decode (%s); passing original bytes through",
            type(exc).__name__,
        )
        return raw, content_type or "application/octet-stream"
