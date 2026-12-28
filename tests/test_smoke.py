"""picture_immich smoke test, contract-level.

Does not boot Tesserae or hit a real Immich. Verifies:

* plugin.json parses and declares the cell options the
  cell-editor + composer assume.
* server.py imports cleanly and exposes the three plugin-contract
  entry points (``fetch``, ``choices``, ``blueprint``).
* ``blueprint()`` returns a Flask Blueprint with the routes the
  admin pages link to.

The host-side widget loader has its own broader test; this
smoke is here so a regression in the manifest or server module
fails before install rather than at first render.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_plugin_manifest_declares_expected_cell_options() -> None:
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "Picture, Immich"
    assert manifest["kind"] == "widget"
    names = {opt["name"] for opt in manifest["cell_options"]}
    assert names == {
        "library_id",
        "mode",
        "album_id",
        "tag_id",
        "match",
        "daily",
        "daily_at",
        "orientation",
        "pair_gap",
        "pair_divider",
        "scale",
        "keep_faces",
        "resolution",
        "show_caption",
        "caption_format",
        "pinned_asset",
    }
    library_opt = next(o for o in manifest["cell_options"] if o["name"] == "library_id")
    assert library_opt["choices_from"] == "libraries"
    album_opt = next(o for o in manifest["cell_options"] if o["name"] == "album_id")
    assert album_opt["choices_from"] == "albums"
    for name in ("album_id", "tag_id", "match"):
        opt = next(o for o in manifest["cell_options"] if o["name"] == name)
        assert opt["show_if"] == {"mode": "albums_tags"}
    caption_opt = next(o for o in manifest["cell_options"] if o["name"] == "caption_format")
    assert caption_opt["show_if"] == {"show_caption": True}
    # Lineups can still draw another photo or pin one.
    assert manifest["lineups"] == {"pin_option": "pinned_asset", "noun": "photos", "draw": True}


@pytest.mark.parametrize("name", ["libraries", "albums", "tags"])
def test_empty_choices_are_editor_guidance(name, monkeypatch, tmp_path) -> None:
    server = _load_server()
    monkeypatch.setattr(server, "_data_dir", lambda: tmp_path)
    rows = server.choices(name)
    assert len(rows) == 1
    assert rows[0]["value"] == ""
    assert rows[0]["label"]
    assert rows[0].get("note") is True


def test_server_module_exposes_plugin_contract() -> None:
    # The test fixture is bare metal: server.py imports Flask + the
    # host's plugin_http, which both need to be on sys.path. Skip if
    # the host isn't reachable so the test stays useful in standalone
    # CI on the widget repo too.
    flask = pytest.importorskip("flask")
    try:
        import app.plugin_http  # noqa: F401
    except Exception:
        pytest.skip("host app.plugin_http not importable; skipping contract probe")

    import sys

    sys.path.insert(0, str(ROOT))
    try:
        import server  # type: ignore[import-not-found]
    finally:
        sys.path.remove(str(ROOT))

    assert callable(server.fetch)
    assert callable(server.choices)
    assert callable(server.blueprint)
    bp = server.blueprint()
    assert isinstance(bp, flask.Blueprint)
    # Without actually registering against an app, we can't enumerate
    # rules. Just confirm the blueprint object came back; rule-level
    # checks live in the host-side widget-loader tests.
    assert bp.name == "picture_immich_admin"


def _load_server():
    """Import the widget's server module, or skip if the host isn't on
    the path (keeps the widget repo's standalone CI green)."""
    pytest.importorskip("flask")
    pytest.importorskip("PIL")
    try:
        import app.plugin_http  # noqa: F401
    except Exception:
        pytest.skip("host app.plugin_http not importable; skipping server probe")
    import sys

    sys.path.insert(0, str(ROOT))
    try:
        import server  # type: ignore[import-not-found]
    finally:
        if str(ROOT) in sys.path:
            sys.path.remove(str(ROOT))
    return server


def test_random_prefers_v3_search_endpoint(monkeypatch) -> None:
    # Immich v3 removed GET /api/assets/random for POST /api/search/random.
    # The primary path must hit the new endpoint; the legacy GET must not
    # be called when the new one succeeds.
    server = _load_server()
    calls: list[str] = []

    def fake_post(url, headers, body, timeout):
        calls.append(("POST", url, body))
        return [{"id": "a1", "originalMimeType": "image/jpeg"}]

    def fake_get(url, **kwargs):
        calls.append(("GET", url))
        raise AssertionError("legacy GET should not be called on v3 success")

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "fetch_json", fake_get)
    out = server._fetch_random_assets("http://immich", "key")
    assert out == [{"id": "a1", "originalMimeType": "image/jpeg"}]
    assert calls[0][0] == "POST" and calls[0][1].endswith("/api/search/random")
    # ``withExif`` must be requested or Immich omits ``exifInfo`` and
    # the caption loses its location.
    assert calls[0][2] == {"size": 20, "withExif": True}


def test_random_falls_back_to_legacy_get(monkeypatch) -> None:
    # Pre-v3 servers 404 the new endpoint; the widget must fall back to
    # the legacy GET so existing installs keep working.
    server = _load_server()

    def fake_post(url, headers, body, timeout):
        raise RuntimeError("404 Not Found")

    def fake_get(url, **kwargs):
        assert url.endswith("/api/assets/random?count=20")
        return [{"id": "legacy", "originalMimeType": "image/png"}]

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "fetch_json", fake_get)
    out = server._fetch_random_assets("http://immich", "key")
    assert out == [{"id": "legacy", "originalMimeType": "image/png"}]


def test_album_uses_search_random_with_albumids(monkeypatch) -> None:
    # Immich v3's GET /api/albums/{id} no longer embeds assets, so album
    # mode must query POST /api/search/random with albumIds. Confirm the
    # album id is passed through in the request body.
    server = _load_server()
    seen: dict = {}

    def fake_post(url, headers, body, timeout):
        seen["url"] = url
        seen["body"] = body
        return [{"id": "in_album", "originalMimeType": "image/jpeg"}]

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(
        server,
        "fetch_json",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no legacy")),
    )
    out = server._fetch_random_assets("http://immich", "key", "album-123")
    assert out == [{"id": "in_album", "originalMimeType": "image/jpeg"}]
    assert seen["url"].endswith("/api/search/random")
    assert seen["body"] == {
        "size": 20,
        "withExif": True,
        "albumIds": ["album-123"],
        "type": "IMAGE",
    }


def test_album_falls_back_to_album_detail_assets(monkeypatch) -> None:
    # Pre-v3 servers: POST search/random may not exist, so fall back to the
    # album detail endpoint and read its embedded assets array.
    server = _load_server()

    def fake_post(url, headers, body, timeout):
        raise RuntimeError("404")

    def fake_get(url, **kwargs):
        assert "/api/albums/album-123" in url
        return {
            "id": "album-123",
            "assets": [{"id": "legacy_album", "originalMimeType": "image/png"}],
        }

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "fetch_json", fake_get)
    out = server._fetch_random_assets("http://immich", "key", "album-123")
    assert out == [{"id": "legacy_album", "originalMimeType": "image/png"}]


def test_random_returns_none_when_both_paths_fail(monkeypatch) -> None:
    server = _load_server()
    monkeypatch.setattr(
        server,
        "_post_json",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(
        server,
        "fetch_json",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert server._fetch_random_assets("http://immich", "key") is None


def test_location_of_reads_reverse_geocoded_exif() -> None:
    # ``exifInfo`` city / state / country come from Immich's reverse
    # geocoder; the caption shows them joined, deduped, and skips
    # blanks and non-string values.
    server = _load_server()
    assert (
        server._location_of(
            {
                "exifInfo": {
                    "city": "Melbourne",
                    "state": "Victoria",
                    "country": "Australia",
                }
            }
        )
        == "Melbourne, Victoria, Australia"
    )
    assert (
        server._location_of(
            {"exifInfo": {"city": "Singapore", "state": "", "country": "Singapore"}}
        )
        == "Singapore"
    )
    assert server._location_of({"exifInfo": {"city": None, "country": "  "}}) is None
    assert server._location_of({"exifInfo": {}}) is None
    assert server._location_of({}) is None


def test_memory_mode_enriches_location_from_asset_detail(monkeypatch) -> None:
    # Immich's memories response embeds assets without the exif join,
    # so memory mode must fetch the asset detail to get the location.
    server = _load_server()

    def fake_get(url, **kwargs):
        if "/api/memories" in url:
            return [
                {
                    "data": {"year": 2},
                    "assets": [{"id": "m1", "fileCreatedAt": "2024-08-28T00:00:00Z"}],
                }
            ]
        assert url.endswith("/api/assets/m1")
        return {
            "id": "m1",
            "exifInfo": {"city": "Sausalito", "country": "United States of America"},
        }

    monkeypatch.setattr(server, "fetch_json", fake_get)
    monkeypatch.setattr(server, "_unwrap_token", lambda stored: stored)
    lib = {"url": "http://immich", "api_key_secret": "key"}
    picked = server._pick_asset_memory(lib)
    assert picked["asset_id"] == "m1"
    assert picked["location"] == "Sausalito, United States of America"


def test_pickers_carry_location(monkeypatch) -> None:
    server = _load_server()
    asset = {
        "id": "a1",
        "originalMimeType": "image/jpeg",
        "fileCreatedAt": "2024-03-15T00:00:00Z",
        "exifInfo": {"city": "Lyon", "country": "France"},
    }
    monkeypatch.setattr(server, "_fetch_random_assets", lambda *a, **k: [asset])
    monkeypatch.setattr(server, "_album_image_pool", lambda *a, **k: None)
    monkeypatch.setattr(server, "_unwrap_token", lambda stored: stored)
    lib = {"url": "http://immich", "api_key_secret": "key"}
    picked = server._pick_asset_random(lib)
    assert picked["location"] == "Lyon, France"
    picked = server._pick_asset_album(lib, "album-1")
    assert picked["location"] == "Lyon, France"


def test_pickers_prefer_local_date_over_utc(monkeypatch) -> None:
    # An evening photo in UTC+2: fileCreatedAt is already the next day in
    # UTC, localDateTime is the date the photographer saw.
    server = _load_server()
    asset = {
        "id": "a1",
        "originalMimeType": "image/jpeg",
        "fileCreatedAt": "2026-08-22T21:30:00.000Z",
        "localDateTime": "2026-08-22T23:30:00.000Z",
    }
    monkeypatch.setattr(server, "_fetch_random_assets", lambda *a, **k: [asset])
    monkeypatch.setattr(server, "_unwrap_token", lambda stored: stored)
    lib = {"url": "http://immich", "api_key_secret": "key"}
    assert server._pick_asset_random(lib)["taken_at"] == "2026-08-22T23:30:00.000Z"
    del asset["localDateTime"]
    assert server._pick_asset_random(lib)["taken_at"] == "2026-08-22T21:30:00.000Z"


class _FakeTimeline:
    """Fake Immich for the album timeline path: two time buckets, assets
    owned by two users, one trashed asset and one video to skip."""

    def __init__(self, mimes: dict | None = None) -> None:
        self.mimes = mimes or {}
        self.bucket_calls: list[str] = []
        self.buckets = {
            "2026-08-01T00:00:00.000Z": {
                "id": ["mine", "partner-1", "trashed", "video"],
                "ownerId": ["me", "partner", "partner", "me"],
                "isImage": [True, True, True, False],
                "isTrashed": [False, False, True, False],
            },
            "2026-07-01T00:00:00.000Z": {
                "id": ["partner-2"],
                "ownerId": ["partner"],
                "isImage": [True],
                "isTrashed": [False],
            },
        }

    def __call__(self, url, **kwargs):
        import urllib.parse

        parsed = urllib.parse.urlparse(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if parsed.path == "/api/timeline/buckets":
            assert query["albumId"] == "album-1"
            return [{"timeBucket": tb, "count": len(c["id"])} for tb, c in self.buckets.items()]
        if parsed.path == "/api/timeline/bucket":
            assert query["albumId"] == "album-1"
            self.bucket_calls.append(query["timeBucket"])
            return self.buckets[query["timeBucket"]]
        if parsed.path.startswith("/api/assets/"):
            asset_id = parsed.path.rsplit("/", 1)[1]
            return {
                "id": asset_id,
                "originalMimeType": self.mimes.get(asset_id, "image/jpeg"),
                "fileCreatedAt": "2026-08-22T10:00:00Z",
                "exifInfo": {"city": "Otterlo", "country": "Netherlands"},
            }
        raise AssertionError(f"unexpected URL {url}")


def test_album_timeline_lists_every_members_images(monkeypatch) -> None:
    # Shared albums: search/random only returns the key owner's assets, so
    # album ids come from the timeline API, which covers every member's.
    server = _load_server()
    fake = _FakeTimeline()
    monkeypatch.setattr(server, "fetch_json", fake)
    seen: set[str] = set()
    for _ in range(60):
        fake.bucket_calls.clear()
        images, _remaining = server._album_image_pool("http://immich", "key", "album-1")
        seen.update(image["id"] for image in images)
        # One bucket per render, however many the album has.
        assert len(fake.bucket_calls) == 1
    assert seen == {"mine", "partner-1", "partner-2"}


def test_album_timeline_weights_buckets_by_count(monkeypatch) -> None:
    server = _load_server()
    fake = _FakeTimeline()
    monkeypatch.setattr(server, "fetch_json", fake)
    for _ in range(400):
        server._album_image_pool("http://immich", "key", "album-1")
    # Counts are 4 and 1, so the August bucket comes up about 80% of the time.
    august = fake.bucket_calls.count("2026-08-01T00:00:00.000Z") / len(fake.bucket_calls)
    assert 0.7 < august < 0.9


def test_album_timeline_skips_a_bucket_without_images(monkeypatch) -> None:
    server = _load_server()
    fake = _FakeTimeline()
    fake.buckets["2026-06-01T00:00:00.000Z"] = {
        "id": ["clip"],
        "isImage": [False],
        "isTrashed": [False],
    }
    monkeypatch.setattr(server, "fetch_json", fake)
    for _ in range(40):
        images, _remaining = server._album_image_pool("http://immich", "key", "album-1")
        assert images and all(image["id"] != "clip" for image in images)


def test_album_pick_covers_partner_assets(monkeypatch) -> None:
    server = _load_server()
    monkeypatch.setattr(server, "fetch_json", _FakeTimeline())
    monkeypatch.setattr(
        server,
        "_post_json",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no search/random")),
    )
    monkeypatch.setattr(server, "_unwrap_token", lambda stored: stored)
    lib = {"url": "http://immich", "api_key_secret": "key"}
    seen = {server._pick_asset_album(lib, "album-1")["asset_id"] for _ in range(60)}
    assert seen == {"mine", "partner-1", "partner-2"}
    picked = server._pick_asset_album(lib, "album-1")
    assert picked["location"] == "Otterlo, Netherlands"
    assert picked["taken_at"] == "2026-08-22T10:00:00Z"


def test_album_pick_skips_heic_without_decoder(monkeypatch) -> None:
    server = _load_server()
    monkeypatch.setattr(server, "_HEIF_AVAILABLE", False)
    monkeypatch.setattr(server, "fetch_json", _FakeTimeline({"mine": "image/heic"}))
    for _ in range(40):
        picked = server._pick_asset_album_timeline("http://immich", "key", "album-1")
        assert picked["asset_id"] in {"partner-1", "partner-2"}


def test_album_falls_back_to_search_random_without_timeline(monkeypatch) -> None:
    server = _load_server()

    def fake_get(url, **kwargs):
        raise RuntimeError("404 no timeline API")

    monkeypatch.setattr(server, "fetch_json", fake_get)
    monkeypatch.setattr(
        server,
        "_post_json",
        lambda *a, **k: [{"id": "own", "originalMimeType": "image/jpeg"}],
    )
    monkeypatch.setattr(server, "_unwrap_token", lambda stored: stored)
    lib = {"url": "http://immich", "api_key_secret": "key"}
    assert server._pick_asset_album(lib, "album-1")["asset_id"] == "own"


# ----- caption_format --------------------------------------------------

_FORMAT = "{D}/{M}/{YYYY} - {city}, {state}, {cc}"
_PLACE = {"city": "Otterlo", "state": "Gelderland", "country": "The Netherlands", "cc": "NL"}


def _caption(fmt: str, **overrides) -> str:
    server = _load_server()
    args = {
        "taken_at": "2026-08-02T23:30:00.000Z",
        "place": dict(_PLACE),
        "library_name": "Home",
        "memory_year": None,
    }
    args.update(overrides)
    return server._format_caption(fmt, server._caption_values(**args))


def test_caption_format_fills_every_field() -> None:
    assert _caption(_FORMAT) == "2/8/2026 - Otterlo, Gelderland, NL"
    assert _caption("{DD}.{MM}.{YY}") == "02.08.26"
    assert _caption("{D} {MMMM} {YYYY}, {library}") == "2 August 2026, Home"
    assert _caption("{MMM} {YYYY} - {country}") == "Aug 2026 - The Netherlands"
    assert _caption("{memory}: {YYYY}", memory_year=3) == "3 years ago: 2026"
    assert _caption("{memory}", memory_year=1) == "1 year ago"


def test_caption_format_leaves_out_empty_fields_with_their_separator() -> None:
    def place(**kw):
        return {k: v for k, v in _PLACE.items() if k not in kw}

    assert _caption(_FORMAT, place=place(state=1)) == "2/8/2026 - Otterlo, NL"
    assert _caption(_FORMAT, place=place(city=1)) == "2/8/2026 - Gelderland, NL"
    assert _caption(_FORMAT, place={"city": "Otterlo", "state": "Gelderland"}) == (
        "2/8/2026 - Otterlo, Gelderland"
    )
    assert _caption(_FORMAT, place={"state": "Gelderland"}) == "2/8/2026 - Gelderland"
    assert _caption(_FORMAT, place=None) == "2/8/2026"


def test_caption_format_keeps_text_around_the_fields() -> None:
    assert _caption("({city}, {cc})") == "(Otterlo, NL)"
    assert _caption("({city}, {cc})", place={"city": "Otterlo"}) == "(Otterlo)"
    assert _caption("({city}, {cc})", place={"cc": "NL"}) == "(NL)"
    assert _caption("({city}, {cc})", place=None) == ""
    assert _caption("Taken {D}/{M} {nope}") == "Taken 2/8 {nope}"


def test_caption_format_without_a_date_still_shows_the_rest() -> None:
    assert _caption(_FORMAT, taken_at=None) == "Otterlo, Gelderland, NL"
    assert _caption(_FORMAT, taken_at="not a date") == "Otterlo, Gelderland, NL"


def test_place_of_keeps_the_fields_apart() -> None:
    server = _load_server()
    exif = {"city": " Lyon ", "state": "", "country": "France"}
    assert server._place_of({"exifInfo": exif}) == {
        "city": "Lyon",
        "country": "France",
        "cc": "FR",
    }
    assert server._place_of({"exifInfo": {"country": "Atlantis"}})["cc"] == "Atlantis"
    assert server._place_of({"exifInfo": {}}) is None
    assert server._place_of({}) is None


def test_fetch_returns_a_caption_only_when_a_format_is_set(monkeypatch) -> None:
    server = _load_server()
    asset = {
        "asset_id": "a1",
        "taken_at": "2026-08-02T23:30:00.000Z",
        "location": "Otterlo, Gelderland, The Netherlands",
        "place": dict(_PLACE),
    }
    monkeypatch.setattr(server, "_by_id", lambda *a: {"id": "lib", "name": "Home"})
    monkeypatch.setattr(server, "_data_dir", lambda: None)
    monkeypatch.setattr(server, "_pick_asset_random", lambda lib, *_: asset)
    base = {"library_id": "lib", "mode": "random"}
    assert server.fetch(base, {}, ctx={})["caption"] is None
    out = server.fetch({**base, "caption_format": _FORMAT}, {}, ctx={})
    assert out["caption"] == "2/8/2026 - Otterlo, Gelderland, NL"


def test_fetch_asks_the_proxy_for_the_cell_size(monkeypatch) -> None:
    server = _load_server()
    asset = {"asset_id": "a1", "taken_at": None, "location": None, "place": {}}
    monkeypatch.setattr(server, "_by_id", lambda *a: {"id": "lib", "name": "Home"})
    monkeypatch.setattr(server, "_data_dir", lambda: None)
    monkeypatch.setattr(server, "_pick_asset_random", lambda lib, *_: asset)
    base = {"library_id": "lib", "mode": "random"}
    assert server.fetch(base, {}, ctx={})["image_url"].endswith("/lib/a1")
    out = server.fetch(base, {}, ctx={"cell_w": 3840, "cell_h": 2160})
    assert out["image_url"].endswith("/lib/a1?w=3840&h=2160")


def _jpeg(size: tuple[int, int]) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (200, 100, 50)).save(buf, "JPEG")
    return buf.getvalue()


def _proxy(monkeypatch, server, responses: dict[str, bytes]):
    flask = pytest.importorskip("flask")
    import io

    asked: list[str] = []

    class _Resp(io.BytesIO):
        headers = {"Content-Type": "image/jpeg"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        asked.append(req.full_url)
        for marker, body in responses.items():
            if marker in req.full_url:
                return _Resp(body)
        raise AssertionError(req.full_url)

    monkeypatch.setattr(
        server, "_by_id", lambda *a: {"url": "http://immich", "api_key_secret": "k"}
    )
    monkeypatch.setattr(server, "_data_dir", lambda: None)
    monkeypatch.setattr(server, "_unwrap_token", lambda v: "key")
    monkeypatch.setattr(server.urllib.request, "urlopen", fake_urlopen)
    app = flask.Flask(__name__)
    app.register_blueprint(server.blueprint(), url_prefix="/plugins/picture_immich")
    return app.test_client(), asked


def _size(data: bytes) -> tuple[int, int]:
    import io

    from PIL import Image

    return Image.open(io.BytesIO(data)).size


def test_a_small_cell_is_served_from_the_preview(monkeypatch) -> None:
    server = _load_server()
    client, asked = _proxy(
        monkeypatch,
        server,
        {"size=preview": _jpeg((2560, 1440)), "original": _jpeg((6000, 4000))},
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1?w=800&h=480")
    assert resp.status_code == 200
    assert not any("original" in u for u in asked)
    assert _size(resp.data) == (853, 480)


def test_a_4k_cell_reads_the_original_and_covers_it(monkeypatch) -> None:
    server = _load_server()
    client, asked = _proxy(
        monkeypatch,
        server,
        {"size=preview": _jpeg((2560, 1440)), "original": _jpeg((6000, 4000))},
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1?w=3840&h=2160")
    assert asked[-1].endswith("/api/assets/a1/original")
    assert _size(resp.data) == (3840, 2560)


def test_a_small_original_is_never_enlarged(monkeypatch) -> None:
    server = _load_server()
    client, _ = _proxy(
        monkeypatch,
        server,
        {"size=preview": _jpeg((1200, 800)), "original": _jpeg((1200, 800))},
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1?w=3840&h=2160")
    assert _size(resp.data) == (1200, 800)


def test_without_a_cell_size_the_old_2000px_preview_path_stays(monkeypatch) -> None:
    server = _load_server()
    client, asked = _proxy(
        monkeypatch,
        server,
        {"size=preview": _jpeg((2560, 1440)), "original": _jpeg((6000, 4000))},
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1")
    assert not any("original" in u for u in asked)
    assert _size(resp.data) == (2000, 1125)


def test_resolution_defaults_to_standard() -> None:
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    resolution = next(o for o in manifest["cell_options"] if o["name"] == "resolution")
    assert resolution["default"] == "standard"
    assert {c["value"] for c in resolution["choices"]} == {"standard", "full"}


@pytest.mark.parametrize(
    "ctx,query",
    [({}, "?full=1"), ({"cell_w": 3840, "cell_h": 2160}, "?w=3840&h=2160&full=1")],
)
def test_full_resolution_keeps_the_cell_size_in_the_url(
    monkeypatch, ctx, query
) -> None:
    server = _load_server()
    asset: dict = {"asset_id": "a1", "taken_at": None, "location": None, "place": {}}
    monkeypatch.setattr(server, "_by_id", lambda *a: {"id": "lib", "name": "Home"})
    monkeypatch.setattr(server, "_data_dir", lambda: None)
    monkeypatch.setattr(server, "_pick_asset_random", lambda lib, *_: asset)
    out = server.fetch(
        {"library_id": "lib", "mode": "random", "resolution": "full"}, {}, ctx=ctx
    )
    assert out["image_url"].endswith("/lib/a1" + query)


@pytest.mark.parametrize(
    "query,size", [("", (3840, 2560)), ("&w=800&h=480", (800, 533))]
)
def test_full_resolution_reads_the_original_first(monkeypatch, query, size) -> None:
    server = _load_server()
    client, asked = _proxy(
        monkeypatch,
        server,
        {"size=preview": _jpeg((2560, 1440)), "original": _jpeg((6000, 4000))},
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1?full=1" + query)
    assert resp.status_code == 200
    assert asked == ["http://immich/api/assets/a1/original"]
    assert _size(resp.data) == size


@pytest.mark.parametrize("failure", [403, 404, "offline"])
def test_full_resolution_falls_back_to_preview(monkeypatch, failure) -> None:
    import urllib.error

    server = _load_server()
    client, asked = _proxy(monkeypatch, server, {"size=preview": _jpeg((2560, 1440))})
    open_preview = server.urllib.request.urlopen

    def urlopen(req, timeout=0):
        if req.full_url.endswith("/original"):
            asked.append(req.full_url)
            if failure == "offline":
                raise urllib.error.URLError("offline")
            raise urllib.error.HTTPError(req.full_url, failure, "unavailable", {}, None)
        return open_preview(req, timeout=timeout)

    monkeypatch.setattr(server.urllib.request, "urlopen", urlopen)
    resp = client.get("/plugins/picture_immich/image/lib/a1?full=1&w=3840&h=2160")
    assert resp.status_code == 200
    assert asked == [
        "http://immich/api/assets/a1/original",
        "http://immich/api/assets/a1/thumbnail?size=preview",
    ]
    assert _size(resp.data) == (2560, 1440)


def test_full_resolution_never_enlarges_a_small_original(monkeypatch) -> None:
    server = _load_server()
    client, _ = _proxy(monkeypatch, server, {"original": _jpeg((1200, 800))})
    resp = client.get("/plugins/picture_immich/image/lib/a1?full=1")
    assert _size(resp.data) == (1200, 800)


def test_lineup_thumbnails_ignore_full_resolution(monkeypatch) -> None:
    server = _load_server()
    client, asked = _proxy(monkeypatch, server, {"size=thumbnail": _jpeg((800, 600))})
    resp = client.get(
        "/plugins/picture_immich/image/lib/a1?thumb=1&full=1&w=3840&h=2160"
    )
    assert resp.status_code == 200
    assert asked == ["http://immich/api/assets/a1/thumbnail?size=thumbnail"]
    assert _size(resp.data) == (320, 240)
    assert resp.headers["Cache-Control"] == "private, max-age=3600"


def test_full_resolution_skips_an_original_it_cannot_draw(monkeypatch) -> None:
    """A RAW original is not an image Pillow can open: Full shows the preview,
    as Standard does, instead of handing the raw bytes to the cell."""
    import io

    from PIL import Image

    server = _load_server()
    raw = b"II*\x00not-an-image-raw-sensor-data" * 50
    client, asked = _proxy(
        monkeypatch, server, {"size=preview": _jpeg((2560, 1440)), "original": raw}
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1?full=1&w=1920&h=1080")
    assert resp.status_code == 200
    assert asked[0].endswith("/original") and "size=preview" in asked[1]
    assert Image.open(io.BytesIO(resp.data)).size == (1920, 1080)


def test_full_resolution_skips_an_original_past_the_pixel_limit(monkeypatch) -> None:
    import io

    from PIL import Image

    server = _load_server()
    huge = io.BytesIO()
    Image.new("L", (16000, 12000)).save(huge, "PNG")
    client, _ = _proxy(
        monkeypatch,
        server,
        {"size=preview": _jpeg((2560, 1440)), "original": huge.getvalue()},
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1?full=1&w=1920&h=1080")
    assert resp.status_code == 200
    assert Image.open(io.BytesIO(resp.data)).size == (1920, 1080)


def test_full_resolution_skips_an_original_over_the_size_limit(monkeypatch) -> None:
    import io

    from PIL import Image

    server = _load_server()
    monkeypatch.setattr(server, "FULL_ORIGINAL_MAX_BYTES", 1000)
    client, asked = _proxy(
        monkeypatch,
        server,
        {"size=preview": _jpeg((2560, 1440)), "original": _jpeg((4000, 3000))},
    )
    resp = client.get("/plugins/picture_immich/image/lib/a1?full=1&w=1920&h=1080")
    assert resp.status_code == 200
    assert "size=preview" in asked[-1]
    assert Image.open(io.BytesIO(resp.data)).size == (1920, 1080)
