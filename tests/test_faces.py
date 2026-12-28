"""Opt-in Fill framing. The only assets and responses here are synthetic."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = {
    "id": "demo",
    "name": "Test",
    "url": "https://example.invalid:2283/photos",
    "api_key_secret": "test",
}
OPTIONS = {"library_id": "demo", "mode": "random", "scale": "fill", "keep_faces": True}
CELL = {"cell_w": 600, "cell_h": 600}


def photo(name, width=1200, height=600, **extra):
    return {
        "id": name,
        "type": "IMAGE",
        "width": width,
        "height": height,
        "originalMimeType": "image/jpeg",
        "isEdited": False,
        "exifInfo": {"city": "Lyon"},
        **extra,
    }


def box(x1, y1, x2, y2, w=1200, h=600):
    return {
        "imageWidth": w,
        "imageHeight": h,
        "boundingBoxX1": x1,
        "boundingBoxY1": y1,
        "boundingBoxX2": x2,
        "boundingBoxY2": y2,
        "id": "private-face",
        "person": {"name": "Private"},
    }


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("app.plugin_http")
    pytest.importorskip("flask")
    pytest.importorskip("PIL")
    monkeypatch.syspath_prepend(str(ROOT))
    import server

    return server


@pytest.fixture
def api(server, monkeypatch, tmp_path):
    state = SimpleNamespace(pool=[photo("a"), photo("b")], calls=[], requests=[], responses={})

    class Connection:
        def __init__(self, host, port, timeout):
            state.calls.append((host, port, timeout))

        def request(self, method, path, headers):
            state.requests.append((method, path, headers))
            self.path = path

        def getresponse(self):
            status, data = state.responses.get(self.path, (200, [box(1000, 50, 1180, 280)]))
            if isinstance(data, Exception):
                raise data
            response = io.BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
            response.status = status
            return response

        def close(self):
            pass

    monkeypatch.setattr(server.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(server, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(server, "_by_id", lambda *_: LIB)
    monkeypatch.setattr(server, "_unwrap_token", lambda key: "synthetic-secret" if key else "")
    monkeypatch.setattr(server, "_fetch_random_assets", lambda *args, **kwargs: list(state.pool))
    monkeypatch.setattr(server, "_detail_asset", lambda base, key, name: photo(name))
    monkeypatch.setattr(server.random, "shuffle", lambda _: None)
    state.fetch = lambda ctx=CELL, **extra: server.fetch({**OPTIONS, **extra}, {}, ctx=ctx)
    return state


def test_switch_is_only_visible_for_fill(server):
    from app.option_conditions import option_visible

    manifest = json.loads((ROOT / "plugin.json").read_text())
    assert manifest["requires"] == ["network:*"]
    specs = manifest["cell_options"]
    switch = next(o for o in specs if o["name"] == "keep_faces")
    assert switch["default"] is False
    assert option_visible(switch, {"scale": "fill"}, specs)
    for scale in ("fit", "center", "stretch", "blurred", None):
        assert not option_visible(switch, {"scale": scale}, specs)


def test_headroom_and_tight_vertical_crop(server):
    # A square cell sees half of this portrait. Aim near the upper two fifths.
    crop = server._face_crop([box(200, 550, 400, 750, 600, 1200)], (600, 600))
    start = 600 * crop["y"] / 100
    assert start == pytest.approx(410)
    large = server._face_crop([box(200, 350, 400, 750, 600, 1200)], (600, 600))
    assert 600 * large["y"] / 100 == pytest.approx(350 - 0.4 * 400)
    low = server._face_crop([box(200, 750, 400, 950, 600, 1200)], (600, 600))
    assert low["y"] == 100
    # With just enough room, the lowest chin takes priority over headroom.
    group = server._face_crop(
        [box(0, 200, 100, 400, 600, 1200), box(0, 580, 100, 800, 600, 1200)], (600, 600)
    )
    assert 600 * group["y"] / 100 == pytest.approx(200)


def test_group_uses_each_boxes_own_scale_and_clamps_edges(server):
    left = box(-12, 0, 90, 120)
    right = box(1980, 0, 2405, 160, 2400, 1200)
    assert server._face_crop([left], (600, 600))["x"] == 0
    assert server._face_crop([right], (600, 600))["x"] == 100
    assert server._face_crop([left, right], (600, 600))["fit"] is True
    group = server._face_crop([box(540, 20, 600, 200), right], (660, 600))
    assert group["x"] == pytest.approx(100)
    assert group["y"] == 50


def test_extreme_aspect_ratios_and_incompatible_coordinates(server):
    face = box(0, 20, 90, 200)
    assert server._face_crop([face], (1, 5000))["fit"]
    assert server._face_crop([face], (5000, 1))["fit"]
    assert server._face_crop([face, box(100, 20, 300, 200, 600, 1200)], (600, 600)) is None
    assert server._face_crop([face], (0, 10)) is None


@pytest.mark.parametrize(
    "faces",
    [
        [],
        None,
        {"faces": []},
        [None, {}],
        [box(0, 0, 100, 200, 0, 200)],
        [box(-30, 0, -10, 30)],
        [box(100, 100, 50, 200)],
        [box(0, True, 10, 10)],
        [box("10", 20, 30, 40)],
        [box(float("nan"), 0, 40, 40)],
        [box(0, 0, 10**400, 40)],
    ],
)
def test_malformed_or_missing_boxes_keep_centre(server, faces):
    assert server._face_crop(faces, (600, 600)) is None


def test_off_other_scales_and_matching_aspect_never_request_faces(server, api):
    old = server.fetch({"library_id": "demo", "mode": "random", "scale": "fill"}, {}, ctx=CELL)
    assert old == api.fetch(keep_faces=False) == api.fetch(keep_faces="false")
    for scale in ("fit", "center", "blurred", "stretch", None):
        assert "crop" not in api.fetch(scale=scale)
    for ctx in ({}, {"cell_w": 400, "cell_h": 200}):
        assert "crop" not in api.fetch(ctx)
    for extra in ({"isEdited": True}, {"isTrashed": True}, {"type": "VIDEO"}):
        api.pool = [photo("a", **extra)]
        assert "crop" not in api.fetch()
    assert not api.calls


def test_only_selected_photo_and_no_private_data(server, api):
    plain = api.fetch(keep_faces=False, caption_format="{city}", resolution="full")
    enabled = api.fetch(caption_format="{city}", resolution="full")
    assert enabled.pop("crop") == {"aspect": 2.0, "frame": 1.0, "x": 100, "y": 50}
    assert enabled == plain and plain["caption"] == "Lyon"
    assert api.calls == [("example.invalid", 2283, 1)]
    ((method, path, headers),) = api.requests
    assert method == "GET" and path == "/photos/api/faces?id=a"
    assert headers["x-api-key"] == "synthetic-secret"
    assert not list(server._data_dir().iterdir())
    assert not any(
        s in json.dumps(enabled)
        for s in ("private-face", "Private", "synthetic-secret", "boundingBox")
    )


@pytest.mark.parametrize(
    "status,data",
    [
        (200, []),
        (200, b"bad json"),
        (200, b" " * (1024 * 1024) + b"[]"),
        (200, TimeoutError()),
        (200, ConnectionResetError()),
        (302, []),
        (401, []),
        (403, []),
        (404, []),
        (500, []),
    ],
)
def test_optional_request_fails_back_to_exact_default(api, status, data):
    api.responses["/photos/api/faces?id=a"] = (status, data)
    assert api.fetch() == api.fetch(keep_faces=False)
    assert len(api.calls) == 1


def test_pin_and_memory_keep_their_selection_and_caption(server, api, monkeypatch):
    monkeypatch.setattr(
        server,
        "_pick_asset_memory",
        lambda *_: server._render_pick(photo("past"), [], memory_year=4),
    )
    for opts, name in [
        ({"pinned_asset": "fixed"}, "fixed"),
        ({"mode": "memory"}, "past"),
        ({"mode": "albums_tags", "tag_id": ["tag"]}, "a"),
    ]:
        enabled = api.fetch(**opts)
        assert enabled.pop("crop")["x"] == 100
        assert enabled["asset_id"] == name and enabled == api.fetch(keep_faces=False, **opts)
        assert api.requests[-1][1] == f"/photos/api/faces?id={name}"


def test_split_positions_each_pane_independently(api):
    api.pool = [photo(name, 600, 1200) for name in ("a", "b")]
    api.responses["/photos/api/faces?id=a"] = (200, [box(20, 0, 130, 120, 600, 1200)])
    api.responses["/photos/api/faces?id=b"] = (200, [box(20, 1100, 130, 1200, 600, 1200)])
    opts = {"orientation": "splitview", "pair_gap": 20}
    ctx = {"cell_w": 980, "cell_h": 480}
    result = api.fetch(ctx, **opts)
    assert result.pop("crop")["y"] == 0
    assert result.pop("mate_crop") == {"aspect": 0.5, "frame": 1, "x": 50, "y": 100}
    assert result == api.fetch(ctx, keep_faces=False, **opts)
    assert len(api.calls) == 2


def test_timeline_mate_checks_for_edits_before_using_boxes(api):
    api.pool = [photo("a", 600, 1200), {"id": "b", "width": 0.5, "height": 1}]
    api.responses["/photos/api/assets/b"] = (200, photo("b", 600, 1200, isEdited=True))
    result = api.fetch({"cell_w": 900, "cell_h": 500}, orientation="splitview")
    assert result["pair_layout"] == "row" and "mate_crop" not in result
    assert [r[1] for r in api.requests] == ["/photos/api/faces?id=a", "/photos/api/assets/b"]


def test_no_credentials_or_unusable_address(server, api):
    for url in (
        "file:///tmp",
        "https://user@example.invalid",
        "http://",
        "http://example.invalid:bad",
    ):
        assert server._framing({**LIB, "url": url}, photo("a"), (500, 500)) is None
    assert server._framing({**LIB, "api_key_secret": ""}, photo("a"), (500, 500)) is None
    assert server._framing(LIB, photo("../other?param=1"), (500, 500)) is None
    assert not api.calls


def test_daily_split_keeps_both_crops_and_handles_lost_permission(api, server, monkeypatch):
    assets = {name: photo(name, 600, 1200) for name in ("a", "b")}
    api.pool = list(assets.values())
    monkeypatch.setattr(server, "_detail_asset", lambda base, key, name, **kw: assets[name])
    api.responses["/photos/api/faces?id=a"] = (200, [box(20, 0, 130, 120, 600, 1200)])
    api.responses["/photos/api/faces?id=b"] = (200, [box(20, 1100, 130, 1200, 600, 1200)])
    opts = {"orientation": "splitview", "daily": True, "pair_gap": 20}
    ctx = {"cell_w": 980, "cell_h": 480, "target_device_id": "desk"}
    first = api.fetch(ctx, **opts)
    assert first["next_change_at"] and first["crop"]["y"] == 0
    assert first["mate_crop"]["y"] == 100
    api.pool = []
    api.requests.clear()
    assert api.fetch(ctx, **opts) == first
    assert [r[1] for r in api.requests] == ["/photos/api/faces?id=a", "/photos/api/faces?id=b"]
    api.responses["/photos/api/faces?id=b"] = (403, {})
    first.pop("mate_crop")
    assert api.fetch(ctx, **opts) == first
