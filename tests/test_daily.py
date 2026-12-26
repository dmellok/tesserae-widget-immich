"""Daily selections across real fetch calls. No live libraries or credentials."""

from __future__ import annotations

import importlib.util
import json
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
DAILY = {"library_id": "home", "mode": "random", "daily": True}
WIDE = {"target_device_id": "desk", "cell_w": 800, "cell_h": 480}


def photo(name):
    return {
        "id": name,
        "width": 300,
        "height": 400,
        "originalMimeType": "image/jpeg",
        "localDateTime": "2025-05-01T12:00:00",
        "exifInfo": {"city": "Lyon"},
    }


@pytest.fixture
def lib(monkeypatch, tmp_path):
    pytest.importorskip("app.plugin_http")
    pytest.importorskip("flask")
    pytest.importorskip("PIL")
    monkeypatch.syspath_prepend(str(ROOT))
    import server

    state = SimpleNamespace(
        server=server,
        now=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        zone=ZoneInfo("Asia/Shanghai"),
        draws=[],
        pool=None,
        detail={},
        folder=tmp_path,
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now.astimezone(tz)

    def search(url, headers, body, timeout):
        state.draws.append(body)
        if state.pool is not None:
            return list(state.pool)
        return [photo(f"pick{len(state.draws)}")]

    def get(url, **kwargs):
        if "/api/timeline/" in url:
            return None
        assert "/api/assets/" in url
        name = url.rsplit("/", 1)[1]
        item = state.detail.get(name, photo(name))
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(server, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        server,
        "_by_id",
        lambda _, key: {
            "id": key,
            "url": "http://immich",
            "api_key_secret": "synthetic",
        },
    )
    monkeypatch.setattr(server, "_unwrap_token", lambda token: token)
    monkeypatch.setattr(server, "app_timezone", lambda: state.zone)
    monkeypatch.setattr(server, "datetime", Clock)
    monkeypatch.setattr(server, "_post_json", search)
    monkeypatch.setattr(server, "fetch_json", get)
    monkeypatch.setattr(server.random, "shuffle", lambda pool: None)
    state.fetch = lambda ctx=WIDE, **opts: server.fetch({**DAILY, **opts}, {}, ctx=ctx)
    return state


def test_controls_are_opt_in():
    manifest = json.loads((ROOT / "plugin.json").read_text())
    opts = {o["name"]: o for o in manifest["cell_options"]}
    assert opts["daily"]["default"] is False
    assert opts["daily"]["show_if"]["mode"] == ["random", "albums_tags"]
    assert opts["daily_at"]["default"] == "08:00"
    assert opts["daily_at"]["show_if"]["daily"] is True
    assert manifest["render"]["per_device_id"] is True


def test_editor_hides_the_time_until_the_switch_is_on(lib):
    from app.option_conditions import option_visible

    specs = json.loads((ROOT / "plugin.json").read_text())["cell_options"]
    time_field = next(o for o in specs if o["name"] == "daily_at")
    assert not option_visible(time_field, {"mode": "random"}, specs)
    assert not option_visible(time_field, {"mode": "memory", "daily": True}, specs)
    for mode in ("random", "albums_tags", "random_album", "random_tag"):
        assert option_visible(time_field, {"mode": mode, "daily": True}, specs)


def test_default_and_memory_ignore_daily_options(lib, monkeypatch):
    monkeypatch.setattr(lib.server, "_pick_asset_memory", lambda *_: None)
    for opts in ({"daily": False}, {"mode": "memory"}):
        one = lib.fetch(**opts, daily_at="invalid")
        assert "next_change_at" not in one
        assert one["asset_id"] != lib.fetch(**opts)["asset_id"]
    assert not list(lib.folder.iterdir())


def test_day_starts_at_eight_in_tesserae_time(lib):
    midnight = lib.now
    lib.now -= timedelta(seconds=1)
    before = lib.fetch()
    assert before["next_change_at"] == midnight.timestamp()
    lib.now = midnight
    after = lib.fetch()
    assert after["asset_id"] != before["asset_id"]
    lib.now += timedelta(hours=23, minutes=59)
    assert lib.fetch({**WIDE, "fresh": True}) == after
    assert len(lib.draws) == 2
    record = json.loads(next(lib.folder.glob("daily_*.json")).read_text())
    assert record == {"day": "2026-01-01", "asset_id": after["asset_id"], "mate": None}


def test_custom_time_and_bad_input(lib):
    assert "HH:MM" in lib.fetch(daily_at="24:01")["error"]
    assert not lib.draws
    first = lib.fetch(daily_at="08:01")
    lib.now += timedelta(minutes=1)
    assert lib.fetch(daily_at="08:01")["asset_id"] != first["asset_id"]


def test_fresh_module_uses_the_disk_record(lib, monkeypatch):
    first = lib.fetch()
    spec = importlib.util.spec_from_file_location("restarted_widget", ROOT / "server.py")
    restarted = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(restarted)
    for name in ("_data_dir", "_by_id", "_unwrap_token", "datetime", "app_timezone", "fetch_json"):
        monkeypatch.setattr(restarted, name, getattr(lib.server, name))
    monkeypatch.setattr(restarted, "_pick_asset_random", lambda *_: pytest.fail("drew again"))
    assert restarted.fetch(DAILY, {}, ctx=WIDE) == first


@pytest.mark.parametrize(
    ("instant", "at", "day", "next_utc"),
    [
        ("2026-03-08T07:29", "02:30", "2026-03-07", "2026-03-08T07:30"),
        ("2026-03-08T07:30", "02:30", "2026-03-08", "2026-03-09T06:30"),
        ("2026-11-01T05:30", "01:30", "2026-11-01", "2026-11-02T06:30"),
        ("2026-11-01T06:05", "01:30", "2026-11-01", "2026-11-02T06:30"),
        ("2026-11-01T06:30", "01:30", "2026-11-01", "2026-11-02T06:30"),
    ],
)
def test_clock_changes(lib, instant, at, day, next_utc):
    now = (
        datetime.fromisoformat(instant).replace(tzinfo=UTC).astimezone(ZoneInfo("America/New_York"))
    )
    assert lib.server._daily_window(now, at) == (
        day,
        datetime.fromisoformat(next_utc).replace(tzinfo=UTC).timestamp(),
    )


def test_device_source_filters_and_presentation(lib):
    opts = dict(mode="albums_tags", album_id=["a", "b"], tag_id=["t"], match="all")
    first = lib.fetch(**opts)["asset_id"]
    assert lib.fetch(**{**opts, "album_id": ["b", "a", "a"]})["asset_id"] == first
    assert lib.fetch({**WIDE, "target_device_id": "hall"}, **opts)["asset_id"] != first
    for edit in ({"library_id": "other"}, {"tag_id": ["u"]}, {"orientation": "portrait"}):
        assert lib.fetch(**{**opts, **edit})["asset_id"] != first
    resized = lib.fetch({**WIDE, "cell_w": 960}, **opts, resolution="full", caption_format="{city}")
    assert resized["asset_id"] == first and resized["caption"] == "Lyon"
    assert resized["image_url"].endswith("?w=960&h=480&full=1")
    legacy = lib.fetch(mode="random_album", album_id="a", tag_id="old")
    assert legacy["mode"] == "random_album"
    assert legacy["asset_id"] == lib.fetch(mode="albums_tags", album_id=["a"])["asset_id"]


def test_any_and_every_are_separate_and_keep_their_filters(lib, monkeypatch):
    monkeypatch.setattr(lib.server, "_source_count", lambda *_: 1)
    opts = dict(mode="albums_tags", tag_id=["red", "blue"])
    any_id = lib.fetch(**opts)["asset_id"]
    every_id = lib.fetch(match="all", **opts)["asset_id"]
    assert any_id != every_id
    assert lib.fetch(**opts)["asset_id"] == any_id
    assert [len(body["tagIds"]) for body in lib.draws] == [1, 2]


def test_fixed_orientation_rechecks_shape_and_auto_follows_frame(lib):
    wide = {**photo("wide"), "width": 700}
    lib.pool = [wide, photo("tall")]
    assert lib.fetch(orientation="portrait")["asset_id"] == "tall"
    lib.detail["tall"] = {**wide, "id": "tall"}
    lib.pool = [wide, photo("replacement")]
    assert lib.fetch(orientation="portrait")["asset_id"] == "replacement"
    ctx = {**WIDE, "frame_shapes": ["landscape", "portrait"]}
    assert lib.fetch(ctx, orientation="auto")["asset_id"] == "wide"
    assert lib.fetch({**ctx, "cell_w": 300}, orientation="auto")["asset_id"] == "replacement"


def test_pin_browse_and_unsettled_previews_never_advance_the_day(lib):
    lib.fetch({**WIDE, "preview": True, "settled": False})
    assert not list(lib.folder.iterdir())
    first = lib.fetch({**WIDE, "preview": True, "settled": True})
    assert lib.fetch(pinned_asset="fixed")["asset_id"] == "fixed"
    assert lib.fetch(_draw="manual", _browse=0)["asset_id"] != first["asset_id"]
    assert lib.fetch(_browse=1)["asset_id"] != first["asset_id"]
    assert lib.fetch() == first
    lib.now += timedelta(days=1)
    lib.detail["missing"] = None
    lib.fetch(pinned_asset="missing")
    assert json.loads(next(lib.folder.glob("daily_*.json")).read_text())["day"] == "2026-01-01"


def test_next_day_uses_another_candidate_and_one_photo_can_repeat(lib):
    lib.pool = [photo("a"), photo("b")]
    assert lib.fetch()["asset_id"] == "a"
    lib.now += timedelta(days=1)
    assert lib.fetch()["asset_id"] == "b"
    assert len(lib.draws) == 2
    lib.pool = [photo("b")]
    lib.now += timedelta(days=1)
    assert lib.fetch()["asset_id"] == "b"
    assert len(lib.draws) == 3


def test_full_batch_can_retry_once_and_keeps_the_first_pick_on_failure(lib, monkeypatch):
    lib.pool = [photo("a")] * lib.server.SEARCH_BATCH
    assert lib.fetch()["asset_id"] == "a"
    lib.now += timedelta(days=1)
    batches = iter([lib.pool, [photo("b")], [photo("b")] * lib.server.SEARCH_BATCH, []])
    monkeypatch.setattr(lib.server, "_post_json", lambda *_: next(batches))
    assert lib.fetch()["asset_id"] == "b"
    lib.now += timedelta(days=1)
    assert lib.fetch()["asset_id"] == "b"
    assert list(batches) == []


def test_album_timeline_keeps_the_alternate_caption_and_a_singleton(lib, monkeypatch):
    ids = ["a", "b"]
    get = lib.server.fetch_json

    def timeline(url, **kwargs):
        if "/api/timeline/buckets?" in url:
            return [{"timeBucket": "2025-05", "count": len(ids)}]
        if "/api/timeline/bucket?" in url:
            return {"id": ids, "ratio": [0.75] * len(ids)}
        return get(url, **kwargs)

    monkeypatch.setattr(lib.server, "fetch_json", timeline)
    opts = dict(mode="albums_tags", album_id=["family"], caption_format="{city}")
    lib.detail["b"] = {**photo("b"), "exifInfo": {"city": "Paris"}}
    assert lib.fetch(**opts)["asset_id"] == "a"
    lib.now += timedelta(days=1)
    second = lib.fetch(**opts)
    assert second["asset_id"] == "b" and second["caption"] == "Paris"
    ids.remove("a")
    lib.now += timedelta(days=1)
    assert lib.fetch(**opts)["asset_id"] == "b"
    assert not lib.draws


def test_split_holds_both_ids_and_rebuilds_pane_urls(lib):
    lib.pool = [photo("a"), photo("b")]
    first = lib.fetch(orientation="splitview")
    assert first["pair_mate_url"].endswith("/b?w=399&h=480")
    lib.pool = [photo("c"), photo("d")]
    second = lib.fetch(orientation="splitview", pair_gap=20)
    assert second["pair_primary_url"].endswith("/a?w=390&h=480")
    assert second["pair_mate_url"].endswith("/b?w=390&h=480")
    assert len(lib.draws) == 1
    assert "pair_layout" not in lib.fetch(orientation="splitview", pinned_asset="p")
    lib.detail["b"] = {**photo("b"), "isTrashed": True}
    single = lib.fetch(orientation="splitview")
    assert "pair_layout" not in single and single["asset_id"] == "a"
    lib.now += timedelta(days=1)
    lib.pool = [photo(name) for name in "abcd"]
    pair = lib.fetch(orientation="splitview")
    assert pair["asset_id"] == "c" and "/d?" in pair["pair_mate_url"]


def test_bad_candidates_are_not_kept_for_the_day(lib):
    lib.pool = [
        {**photo("movie"), "type": "VIDEO"},
        {**photo("gone"), "isTrashed": True},
        photo("../bad"),
        photo("still"),
    ]
    assert lib.fetch()["asset_id"] == "still"
    assert lib.fetch()["asset_id"] == "still"
    assert len(lib.draws) == 1


def test_decoder_error_is_not_saved(lib, monkeypatch):
    monkeypatch.setattr(lib.server, "_HEIF_AVAILABLE", False)
    lib.pool = [{**photo("x"), "originalMimeType": "image/heic"}]
    assert "HEIC" in lib.fetch()["error"]
    assert not list(lib.folder.glob("daily_*.json"))
    lib.pool = [photo("jpeg")]
    assert lib.fetch()["asset_id"] == "jpeg"


@pytest.mark.parametrize(
    "gone",
    [
        urllib.error.HTTPError("http://immich", 403, "forbidden", {}, None),
        urllib.error.HTTPError("http://immich", 404, "missing", {}, None),
        {**photo("a"), "isTrashed": True},
        {**photo("a"), "type": "VIDEO"},
    ],
)
def test_deleted_photo_is_replaced_but_temporary_error_keeps_selection(lib, gone):
    lib.pool = [photo("a")]
    first = lib.fetch()
    lib.pool = [photo("b")]
    lib.detail["a"] = TimeoutError()
    assert lib.fetch()["image_url"] == first["image_url"]
    lib.detail["a"] = urllib.error.HTTPError("http://immich", 503, "busy", {}, None)
    assert lib.fetch()["asset_id"] == "a"
    assert len(lib.draws) == 1
    lib.detail["a"] = gone
    assert lib.fetch()["asset_id"] == "b"
    assert len(lib.draws) == 2


def test_corrupt_record_and_failed_draw(lib):
    lib.fetch()
    path = next(lib.folder.glob("daily_*.json"))
    path.write_text("{")
    second = lib.fetch()
    assert second["asset_id"] == "pick2"
    lib.now += timedelta(days=1)
    lib.pool = []
    assert "error" in lib.fetch()
    assert json.loads(path.read_text())["asset_id"] == second["asset_id"]
    lib.pool = [photo("recovered")]
    assert lib.fetch()["asset_id"] == "recovered"


def test_unwritable_cache_still_returns_a_photo(lib, monkeypatch):
    monkeypatch.setattr(lib.server, "_data_dir", lambda: lib.folder / "missing")
    assert lib.fetch()["asset_id"] == "pick1"
    assert not list(lib.folder.iterdir())


def test_simultaneous_renders_make_one_selection(lib, monkeypatch):
    draw = lib.server._pick_asset_random

    def slow_draw(*args):
        time.sleep(0.03)
        return draw(*args)

    monkeypatch.setattr(lib.server, "_pick_asset_random", slow_draw)
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda _: lib.fetch(), range(8)))
    assert len(lib.draws) == 1
    assert {r["asset_id"] for r in results} == {"pick1"}
