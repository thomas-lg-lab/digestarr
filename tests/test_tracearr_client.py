"""Unit tests for the Tracearr media source.

Payload shapes are taken from a live Tracearr instance, so these are pinned to what
the API actually returns rather than to a reading of its source.
"""

from datetime import UTC, datetime, timedelta

import pytest
import requests

from src.media_source import PlayStatsSource
from src.tracearr_client import (
    BURST_GAP_SECONDS,
    MAX_PAGES,
    PAGE_SIZE,
    PLAY_STATS_TOP_N,
    TracearrClient,
)

SHOW_ID = "ec84c5ac-5fad-4656-b9c5-cad53644b1bb"
SEASON1_ID = "01ce04c1-b580-4e2c-bd2b-64480085d568"
SEASON2_ID = "29fffdfb-20a0-416a-bf08-807a760f4d52"


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _episode(rating_key, media_id, added, season_key="2982", show_key="2947", title="Un episode"):
    return {
        "media_type": "episode",
        "title": title,
        "year": 2023,
        "server_type": "plex",
        "added_at": _iso(added),
        "media_id": media_id,
        "rating_key": rating_key,
        "parent_rating_key": season_key,
        "grandparent_rating_key": show_key,
    }


class FakeTransport:
    """Serves canned Tracearr responses and records what was asked for."""

    def __init__(self, pages, media=None, children=None, fail_paths=(), servers=()):
        self.pages = pages
        self.servers = [{"server_id": server_id} for server_id in servers]
        self.media = media or {}
        self.children = children or {}
        self.fail_paths = set(fail_paths)
        self.calls = []
        self.headers_seen = []
        self.params_seen = []

    def __call__(self, url, headers=None, params=None, timeout=None):
        path = url.split("/api/v2/public", 1)[1]
        self.calls.append(path)
        self.headers_seen.append(headers or {})
        self.params_seen.append(params or {})

        if path in self.fail_paths:
            raise requests.RequestException(f"boom for {path}")

        if path == "/recently-added":
            cursor = (params or {}).get("cursor")
            index = 0 if cursor is None else int(cursor)
            return _Response(self.pages[index])
        if path == "/servers":
            return _Response({"data": self.servers})
        if path.endswith("/children"):
            return _Response({"data": self.children.get(path.split("/")[2], [])})
        return _Response(self.media.get(path.split("/")[2], {}))


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _client(transport, monkeypatch, **kwargs):
    monkeypatch.setattr("src.tracearr_client.requests.get", transport)
    monkeypatch.setattr("src.tracearr_client.time.sleep", lambda _s: None)
    return TracearrClient("http://tracearr:3000", "trr_pub_secret", **kwargs)


def _cutoff(days=7):
    return datetime.now(UTC) - timedelta(days=days)


class TestRequestBasics:
    """Authentication, paging limits and error handling."""

    @pytest.mark.unit
    def test_sends_bearer_token_and_capped_page_size(self, monkeypatch):
        """The token travels as a bearer header, and pageSize respects Tracearr's cap of 100."""
        transport = FakeTransport([{"data": [], "meta": {}}])
        client = _client(transport, monkeypatch)

        client.get_items_added_since(_cutoff())

        assert transport.headers_seen[0]["Authorization"] == "Bearer trr_pub_secret"
        assert transport.params_seen[0]["pageSize"] == PAGE_SIZE
        assert PAGE_SIZE <= 100

    @pytest.mark.unit
    def test_server_identity_is_empty(self, monkeypatch):
        """Tracearr cannot report the Plex machine identifier, so links need config."""
        client = _client(FakeTransport([{"data": [], "meta": {}}]), monkeypatch)

        assert client.get_server_identity() == {}

    @pytest.mark.unit
    def test_api_token_never_appears_in_a_sanitized_error(self, monkeypatch):
        """A leaked token in a log would outlive the run; it must be redacted."""
        client = _client(FakeTransport([{"data": [], "meta": {}}]), monkeypatch)
        error = RuntimeError("401 for http://tracearr:3000?token=trr_pub_secret")

        message = client._sanitize_error(error)

        assert "trr_pub_secret" not in message
        assert "***" in message

    @pytest.mark.unit
    def test_network_failure_propagates_after_retries(self, monkeypatch):
        """The caller decides what a dead source means, so the error is re-raised."""
        transport = FakeTransport([{"data": [], "meta": {}}], fail_paths=["/recently-added"])
        client = _client(transport, monkeypatch)

        with pytest.raises(requests.RequestException):
            client.get_items_added_since(_cutoff())

        assert transport.calls.count("/recently-added") == 3


class TestPaging:
    """Walking the cursor-paginated feed."""

    @pytest.mark.unit
    def test_stops_at_the_first_row_older_than_the_cutoff(self, monkeypatch):
        """The feed is newest-first, so one old row ends the walk."""
        now = datetime.now(UTC)
        pages = [
            {
                "data": [
                    {"media_type": "movie", "title": "Recent", "added_at": _iso(now), "rating_key": "1"},
                    {
                        "media_type": "movie",
                        "title": "Ancient",
                        "added_at": _iso(now - timedelta(days=40)),
                        "rating_key": "2",
                    },
                ],
                "meta": {"nextCursor": "1"},
            },
            {"data": [], "meta": {}},
        ]
        transport = FakeTransport(pages)
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert [i["title"] for i in items] == ["Recent"]
        assert transport.calls.count("/recently-added") == 1

    @pytest.mark.unit
    def test_follows_the_cursor_across_pages(self, monkeypatch):
        """A full page in range must be followed by its successor."""
        now = datetime.now(UTC)
        pages = [
            {
                "data": [{"media_type": "movie", "title": "A", "added_at": _iso(now), "rating_key": "1"}],
                "meta": {"nextCursor": "1"},
            },
            {
                "data": [{"media_type": "movie", "title": "B", "added_at": _iso(now), "rating_key": "2"}],
                "meta": {},
            },
        ]
        transport = FakeTransport(pages)
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert sorted(i["title"] for i in items) == ["A", "B"]
        assert transport.params_seen[1]["cursor"] == "1"


class TestGrouping:
    """Collapsing raw rows the way Plex's recently-added hub does."""

    @staticmethod
    def _tree():
        media = {
            SHOW_ID: {
                "id": SHOW_ID,
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "year": 2019,
            },
            "ep-a": {"id": "ep-a", "media_type": "episode", "show_media_id": SHOW_ID},
        }
        children = {
            SHOW_ID: [
                {"id": SEASON1_ID, "media_type": "season", "server_type": "plex", "season_number": 1},
                {"id": SEASON2_ID, "media_type": "season", "server_type": "plex", "season_number": 2},
            ],
            SEASON2_ID: [{"id": "ep-a", "media_type": "episode", "episode_number": 24}],
            SEASON1_ID: [],
        }
        return media, children

    @pytest.mark.unit
    def test_burst_spanning_two_seasons_becomes_a_show_entry(self, monkeypatch):
        """A bulk import touching several seasons is one show line, as Plex reports it."""
        now = datetime.now(UTC)
        media, children = self._tree()
        rows = [
            _episode("1", "ep-a", now, season_key=SEASON2_ID),
            _episode("2", "ep-b", now - timedelta(minutes=5), season_key="other-season"),
        ]
        # The show row is in the feed too, so the rating key maps straight to a media id.
        rows.append(
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "year": 2019,
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            }
        )
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 1
        assert items[0]["media_type"] == "show"
        assert items[0]["title"] == "Vinland Saga"

    @pytest.mark.unit
    def test_burst_within_one_season_becomes_a_season_entry(self, monkeypatch):
        """Several episodes of one season arriving together collapse into the season."""
        now = datetime.now(UTC)
        media, children = self._tree()
        rows = [
            _episode("1", "ep-a", now, season_key=SEASON2_ID),
            _episode("2", "ep-b", now - timedelta(minutes=5), season_key=SEASON2_ID),
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 2",
                "added_at": _iso(now),
                "media_id": SEASON2_ID,
                "rating_key": SEASON2_ID,
                "parent_rating_key": "2947",
            },
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "year": 2019,
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 1
        assert items[0]["media_type"] == "season"
        assert items[0]["parent_title"] == "Vinland Saga"
        assert items[0]["media_index"] == 2

    @pytest.mark.unit
    def test_a_lone_episode_stays_an_episode(self, monkeypatch):
        """The weekly drop is the interesting entry; it must not be folded into a season."""
        now = datetime.now(UTC)
        media, children = self._tree()
        rows = [_episode("1", "ep-a", now, season_key=SEASON2_ID, title="Retour au pays")]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 1
        assert items[0]["media_type"] == "episode"
        assert items[0]["grandparent_title"] == "Vinland Saga"
        assert items[0]["parent_media_index"] == 2
        assert items[0]["media_index"] == 24

    @pytest.mark.unit
    def test_episodes_far_apart_are_separate_bursts(self, monkeypatch):
        """Two weekly episodes of one season are two entries, not a collapsed season."""
        now = datetime.now(UTC)
        media, children = self._tree()
        rows = [
            _episode("1", "ep-a", now, season_key=SEASON2_ID),
            _episode("2", "ep-b", now - timedelta(seconds=BURST_GAP_SECONDS * 2), season_key=SEASON2_ID),
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 2
        assert {i["media_type"] for i in items} == {"episode"}

    @pytest.mark.unit
    def test_movies_pass_straight_through(self, monkeypatch):
        """Movies need no grouping and no lookups."""
        now = datetime.now(UTC)
        rows = [{"media_type": "movie", "title": "Inception", "year": 2010, "added_at": _iso(now), "rating_key": "9"}]
        transport = FakeTransport([{"data": rows, "meta": {}}])
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items == [
            {
                "media_type": "movie",
                "title": "Inception",
                "added_at": items[0]["added_at"],
                "year": 2010,
                "rating_key": "9",
            }
        ]
        assert transport.calls == ["/recently-added"]


class TestDeduplication:
    """A bulk import appears as episodes *and* their season and show rows."""

    @pytest.mark.unit
    def test_show_and_season_rows_covered_by_episodes_are_dropped(self, monkeypatch):
        """Plex reports one entry per import; counting the raw rows too would double it."""
        now = datetime.now(UTC)
        media, children = TestGrouping._tree()
        rows = [
            _episode("1", "ep-a", now, season_key=SEASON2_ID),
            _episode("2", "ep-b", now - timedelta(minutes=2), season_key=SEASON2_ID),
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 2",
                "added_at": _iso(now),
                "media_id": SEASON2_ID,
                "rating_key": SEASON2_ID,
                "parent_rating_key": "2947",
            },
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "year": 2019,
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 1

    @pytest.mark.unit
    def test_a_season_with_no_episodes_in_the_window_is_kept(self, monkeypatch):
        """A season added on its own is real news and must survive the dedup."""
        now = datetime.now(UTC)
        media, children = TestGrouping._tree()
        rows = [
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 2",
                "added_at": _iso(now),
                "media_id": SEASON2_ID,
                "rating_key": SEASON2_ID,
                "parent_rating_key": "2947",
            },
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "year": 2019,
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 2
        season = next(i for i in items if i["media_type"] == "season")
        assert season["parent_title"] == "Vinland Saga"
        assert season["media_index"] == 2


class TestEnrichmentResilience:
    """Enrichment is best-effort: a summary with plain titles beats a failed run."""

    @pytest.mark.unit
    def test_lookup_failure_degrades_to_a_bare_title(self, monkeypatch):
        """If the media tree cannot be read, the entry still ships."""
        now = datetime.now(UTC)
        rows = [_episode("1", "ep-a", now, title="Retour au pays")]
        transport = FakeTransport(
            [{"data": rows, "meta": {}}],
            fail_paths=["/media/ep-a"],
        )
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 1
        assert items[0]["title"] == "Retour au pays"
        assert "grandparent_title" not in items[0]

    @pytest.mark.unit
    def test_show_lookups_are_cached_across_entries(self, monkeypatch):
        """Enrichment is per show, not per item — that is what keeps the call count sane."""
        now = datetime.now(UTC)
        media, children = TestGrouping._tree()
        media["ep-b"] = {"id": "ep-b", "media_type": "episode", "show_media_id": SHOW_ID}
        rows = [
            _episode("1", "ep-a", now, season_key=SEASON2_ID),
            _episode("2", "ep-b", now - timedelta(seconds=BURST_GAP_SECONDS * 2), season_key=SEASON2_ID),
        ]
        transport = FakeTransport([{"data": rows, "meta": {}}], media, children)
        client = _client(transport, monkeypatch)

        client.get_items_added_since(_cutoff())

        assert transport.calls.count(f"/media/{SHOW_ID}") == 1
        assert transport.calls.count(f"/media/{SHOW_ID}/children") == 1

    @pytest.mark.unit
    def test_unparseable_payload_is_reported_as_a_value_error(self, monkeypatch):
        """A shape change upstream should fail loudly rather than yield silent nonsense."""
        transport = FakeTransport([{"data": [{"media_type": "movie"}], "meta": {}}])
        client = _client(transport, monkeypatch)

        with pytest.raises(ValueError, match="Unexpected Tracearr response shape"):
            client.get_items_added_since(_cutoff())


class TestFallbackResolution:
    """A show added long ago that just gained episodes is not in the rating-key map."""

    @pytest.mark.unit
    def test_season_resolves_through_an_episode_when_the_show_row_is_absent(self, monkeypatch):
        """Only the episodes are in the window, so the show is reached by climbing."""
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {
                "id": SHOW_ID,
                "media_type": "show",
                "server_type": "plex",
                "title": "Love, Death & Robots",
                "year": 2019,
            },
            "ep-a": {"id": "ep-a", "media_type": "episode", "show_media_id": SHOW_ID},
        }
        children = {
            SHOW_ID: [{"id": SEASON2_ID, "media_type": "season", "server_type": "plex", "season_number": 4}],
            SEASON2_ID: [{"id": "ep-a", "media_type": "episode", "episode_number": 1}],
        }
        rows = [
            _episode("1", "ep-a", now, season_key="s-key", show_key="show-key"),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key="s-key", show_key="show-key"),
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["media_type"] == "season"
        assert items[0]["parent_title"] == "Love, Death & Robots"
        assert items[0]["media_index"] == 4

    @pytest.mark.unit
    def test_show_entry_falls_back_when_the_key_is_unknown(self, monkeypatch):
        """A multi-season burst still names its show without the show row present."""
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {
                "id": SHOW_ID,
                "media_type": "show",
                "server_type": "plex",
                "title": "L'Attaque des Titans",
                "year": 2013,
            },
            "ep-a": {"id": "ep-a", "media_type": "episode", "show_media_id": SHOW_ID},
        }
        rows = [
            _episode("1", "ep-a", now, season_key="s1", show_key="unknown"),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key="s2", show_key="unknown"),
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, {}), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["media_type"] == "show"
        assert items[0]["title"] == "L'Attaque des Titans"
        assert items[0]["year"] == 2013

    @pytest.mark.unit
    def test_episode_without_a_media_id_is_left_unenriched(self, monkeypatch):
        """Nothing to climb from, so the entry ships with what the feed gave."""
        now = datetime.now(UTC)
        row = _episode("1", None, now, title="Sans identifiant")
        row.pop("media_id")
        client = _client(FakeTransport([{"data": [row], "meta": {}}]), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["title"] == "Sans identifiant"
        assert "grandparent_title" not in items[0]

    @pytest.mark.unit
    def test_children_failure_leaves_the_numbering_out(self, monkeypatch):
        """A broken children endpoint must not sink the whole run."""
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {"id": SHOW_ID, "media_type": "show", "server_type": "plex", "title": "Silo", "year": 2023},
            "ep-a": {"id": "ep-a", "media_type": "episode", "show_media_id": SHOW_ID},
        }
        transport = FakeTransport(
            [{"data": [_episode("1", "ep-a", now, title="Adieu")], "meta": {}}],
            media,
            {},
            fail_paths=[f"/media/{SHOW_ID}/children"],
        )
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["grandparent_title"] == "Silo"
        assert "media_index" not in items[0]


class TestMalformedPayloads:
    """Defensive paths for a source that changes shape."""

    @pytest.mark.unit
    def test_non_object_json_is_rejected(self, monkeypatch):
        """A bare list where an object is expected is a contract break, not data."""
        monkeypatch.setattr("src.tracearr_client.requests.get", lambda *a, **kw: _Response([]))
        monkeypatch.setattr("src.tracearr_client.time.sleep", lambda _s: None)
        client = TracearrClient("http://tracearr:3000", "trr_pub_secret")

        with pytest.raises(ValueError, match="Expected a JSON object"):
            client.get_items_added_since(_cutoff())

    @pytest.mark.unit
    def test_data_must_be_a_list(self, monkeypatch):
        """'data' carrying something other than a list is rejected explicitly."""
        client = _client(FakeTransport([{"data": {"nope": True}, "meta": {}}]), monkeypatch)

        with pytest.raises(ValueError, match="Expected 'data' to be a list"):
            client.get_items_added_since(_cutoff())

    @pytest.mark.unit
    def test_server_id_is_forwarded_when_configured(self, monkeypatch):
        """A multi-server Tracearr needs the summary scoped to one server."""
        transport = FakeTransport([{"data": [], "meta": {}}])
        client = _client(transport, monkeypatch, server_id="srv-1")

        client.get_items_added_since(_cutoff())

        assert transport.params_seen[0]["server_id"] == "srv-1"


class TestDefensivePaths:
    """Branches that only fire when Tracearr misbehaves or a library is enormous."""

    @pytest.mark.unit
    def test_show_lookup_failure_via_the_key_map_is_survivable(self, monkeypatch):
        """The show row is in the feed, but fetching the show itself fails."""
        now = datetime.now(UTC)
        rows = [
            _episode("1", "ep-a", now, season_key="s1", show_key="2947"),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key="s2", show_key="2947"),
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
        ]
        transport = FakeTransport([{"data": rows, "meta": {}}], {}, {}, fail_paths=[f"/media/{SHOW_ID}"])
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        # The show entry still ships, named from the episode rather than the show record.
        assert any(i["media_type"] == "show" for i in items)

    @pytest.mark.unit
    def test_season_number_lookup_failure_is_survivable(self, monkeypatch):
        """A season entry ships without its number rather than not at all."""
        now = datetime.now(UTC)
        rows = [
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 2",
                "added_at": _iso(now),
                "media_id": SEASON2_ID,
                "rating_key": SEASON2_ID,
                "parent_rating_key": "2947",
            },
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
        ]
        media = {SHOW_ID: {"id": SHOW_ID, "title": "Vinland Saga"}}
        transport = FakeTransport([{"data": rows, "meta": {}}], media, {}, fail_paths=[f"/media/{SHOW_ID}/children"])
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        season = next(i for i in items if i["media_type"] == "season")
        assert season["parent_title"] == "Vinland Saga"
        assert "media_index" not in season

    @pytest.mark.unit
    def test_seasons_without_an_id_are_skipped(self, monkeypatch):
        """A malformed season entry must not abort the walk for the rest."""
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {"id": SHOW_ID, "title": "Vinland Saga"},
            "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID},
        }
        children = {
            # The id-less season sorts first, so the walk must skip it and carry on.
            SHOW_ID: [
                {"media_type": "season", "server_type": "plex", "season_number": 9},
                {"id": SEASON2_ID, "season_number": 2},
            ],
            SEASON2_ID: [{"id": "ep-a", "episode_number": 7}],
        }
        client = _client(
            FakeTransport([{"data": [_episode("1", "ep-a", now)], "meta": {}}], media, children), monkeypatch
        )

        items = client.get_items_added_since(_cutoff())

        assert items[0]["media_index"] == 7

    @pytest.mark.unit
    def test_page_walk_is_bounded(self, monkeypatch):
        """A cursor that never ends must not spin forever."""
        now = datetime.now(UTC)
        monkeypatch.setattr("src.tracearr_client.MAX_PAGES", 3)
        endless = {
            "data": [{"media_type": "movie", "title": "M", "added_at": _iso(now), "rating_key": "1"}],
            "meta": {"nextCursor": "0"},
        }
        transport = FakeTransport([endless])
        client = _client(transport, monkeypatch)

        client.get_items_added_since(_cutoff())

        assert transport.calls.count("/recently-added") == 3


class TestEdgeBranches:
    """Cases where an optional field is simply absent from the feed."""

    @pytest.mark.unit
    def test_sanitizer_without_a_configured_token(self, monkeypatch):
        """The regex still redacts a token that leaked from somewhere else."""
        monkeypatch.setattr("src.tracearr_client.requests.get", lambda *a, **kw: _Response({}))
        client = TracearrClient("http://tracearr:3000", "")

        assert client._sanitize_error(RuntimeError("saw trr_pub_abc123")) == "saw trr_pub_***"

    @pytest.mark.unit
    def test_movie_without_a_rating_key_is_still_returned(self, monkeypatch):
        """rating_key is optional in the feed; its absence must not drop the entry."""
        now = datetime.now(UTC)
        rows = [{"media_type": "movie", "title": "Sans clé", "added_at": _iso(now)}]
        client = _client(FakeTransport([{"data": rows, "meta": {}}]), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["title"] == "Sans clé"
        assert "rating_key" not in items[0]

    @pytest.mark.unit
    def test_season_entry_without_a_season_rating_key(self, monkeypatch):
        """A season row missing its own key still renders."""
        now = datetime.now(UTC)
        rows = [
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison inconnue",
                "added_at": _iso(now),
                "media_id": SEASON2_ID,
                "parent_rating_key": "2947",
            }
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}]), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["media_type"] == "season"
        assert "rating_key" not in items[0]

    @pytest.mark.unit
    def test_episodes_without_a_show_key_are_not_grouped(self, monkeypatch):
        """Without a shared show key there is nothing to group on, so each stands alone."""
        now = datetime.now(UTC)
        rows = [
            _episode("1", "ep-a", now, season_key="s1", show_key=None),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key="s2", show_key=None),
        ]
        for row in rows:
            row["grandparent_rating_key"] = None
        client = _client(FakeTransport([{"data": rows, "meta": {}}]), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert len(items) == 2
        assert {i["media_type"] for i in items} == {"episode"}

    @pytest.mark.unit
    def test_season_cache_is_reused_between_lookups(self, monkeypatch):
        """The show's children are fetched once even when two seasons are resolved."""
        now = datetime.now(UTC)
        media = {SHOW_ID: {"id": SHOW_ID, "title": "Vinland Saga"}}
        children = {
            SHOW_ID: [
                {"id": SEASON1_ID, "season_number": 1},
                {"id": SEASON2_ID, "season_number": 2},
            ]
        }
        rows = [
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 1",
                "added_at": _iso(now),
                "media_id": SEASON1_ID,
                "rating_key": "2948",
                "parent_rating_key": "2947",
            },
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 2",
                "added_at": _iso(now),
                "media_id": SEASON2_ID,
                "rating_key": "2982",
                "parent_rating_key": "2947",
            },
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
        ]
        transport = FakeTransport([{"data": rows, "meta": {}}], media, children)
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert sorted(i["media_index"] for i in items if i["media_type"] == "season") == [1, 2]
        assert transport.calls.count(f"/media/{SHOW_ID}/children") == 1
        assert transport.calls.count(f"/media/{SHOW_ID}") == 1

    @pytest.mark.unit
    def test_locate_episode_handles_a_show_with_no_seasons(self, monkeypatch):
        """An empty children payload ends the walk instead of looping."""
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {"id": SHOW_ID, "title": "Série vide"},
            "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID},
        }
        client = _client(
            FakeTransport([{"data": [_episode("1", "ep-a", now)], "meta": {}}], media, {SHOW_ID: []}), monkeypatch
        )

        items = client.get_items_added_since(_cutoff())

        assert items[0]["grandparent_title"] == "Série vide"
        assert "media_index" not in items[0]

    @pytest.mark.unit
    def test_season_number_absent_when_no_child_matches(self, monkeypatch):
        """The show has seasons, but none is the one we are looking for."""
        now = datetime.now(UTC)
        media = {SHOW_ID: {"id": SHOW_ID, "title": "Vinland Saga"}}
        children = {SHOW_ID: [{"id": "une-autre-saison", "season_number": 1}]}
        rows = [
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 2",
                "added_at": _iso(now),
                "media_id": SEASON2_ID,
                "rating_key": "2982",
                "parent_rating_key": "2947",
            },
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
        ]
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        season = next(i for i in items if i["media_type"] == "season")
        assert season["parent_title"] == "Vinland Saga"
        assert "media_index" not in season

    @pytest.mark.unit
    def test_episode_absent_from_every_season(self, monkeypatch):
        """Walking all the seasons without finding the episode leaves it unnumbered."""
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {"id": SHOW_ID, "title": "Silo"},
            "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID},
        }
        children = {
            SHOW_ID: [{"id": SEASON1_ID, "season_number": 1}],
            SEASON1_ID: [{"id": "un-autre-episode", "episode_number": 3}],
        }
        client = _client(
            FakeTransport([{"data": [_episode("1", "ep-a", now)], "meta": {}}], media, children), monkeypatch
        )

        items = client.get_items_added_since(_cutoff())

        assert items[0]["grandparent_title"] == "Silo"
        assert "media_index" not in items[0]

    @pytest.mark.unit
    def test_episode_lookup_reuses_the_cache_filled_by_a_season_entry(self, monkeypatch):
        """
        A season entry and a lone episode of the same show share one children fetch:
        the season path warms the cache and the episode path finds it already there.
        """
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {"id": SHOW_ID, "title": "Vinland Saga"},
            "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID},
        }
        children = {
            SHOW_ID: [
                {"id": SEASON1_ID, "season_number": 1},
                {"id": SEASON2_ID, "season_number": 2},
            ],
            SEASON2_ID: [{"id": "ep-a", "episode_number": 24}],
            SEASON1_ID: [],
        }
        rows = [
            # A season row with no episodes of its own inside the window.
            {
                "media_type": "season",
                "server_type": "plex",
                "title": "Saison 1",
                "added_at": _iso(now),
                "media_id": SEASON1_ID,
                "rating_key": "2948",
                "parent_rating_key": "2947",
            },
            {
                "media_type": "show",
                "server_type": "plex",
                "title": "Vinland Saga",
                "added_at": _iso(now),
                "media_id": SHOW_ID,
                "rating_key": "2947",
            },
            # A lone episode from another season of the same show.
            _episode("1", "ep-a", now - timedelta(minutes=1), season_key="2982", show_key="2947"),
        ]
        transport = FakeTransport([{"data": rows, "meta": {}}], media, children)
        client = _client(transport, monkeypatch)

        items = client.get_items_added_since(_cutoff())

        episode = next(i for i in items if i["media_type"] == "episode")
        assert episode["media_index"] == 24
        assert episode["parent_media_index"] == 2
        assert transport.calls.count(f"/media/{SHOW_ID}/children") == 1


class TestServerTypePropagation:
    """The server type has to survive grouping, or the links come out Plex-shaped."""

    @pytest.mark.unit
    def test_jellyfin_type_reaches_every_entry_shape(self, monkeypatch):
        """A Jellyfin library must produce Jellyfin-typed movies, seasons and shows."""
        now = datetime.now(UTC)
        media = {
            SHOW_ID: {"id": SHOW_ID, "title": "Une série", "year": 2020},
            "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID},
        }
        children = {SHOW_ID: [{"id": SEASON2_ID, "season_number": 2}], SEASON2_ID: []}
        rows = [
            {
                "media_type": "movie",
                "title": "Un film",
                "server_type": "jellyfin",
                "added_at": _iso(now),
                "rating_key": "m1",
            },
            # deux épisodes d'une même saison, arrivés ensemble -> entrée saison
            _episode("1", "ep-a", now, season_key=SEASON2_ID, show_key="sk"),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key=SEASON2_ID, show_key="sk"),
        ]
        for row in rows[1:]:
            row["server_type"] = "jellyfin"
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert {i.get("server_type") for i in items} == {"jellyfin"}

    @pytest.mark.unit
    def test_multi_season_burst_keeps_its_type(self, monkeypatch):
        """A show entry is built by hand, so it needs the type threaded explicitly."""
        now = datetime.now(UTC)
        media = {SHOW_ID: {"id": SHOW_ID, "title": "Une série"}, "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID}}
        rows = [
            _episode("1", "ep-a", now, season_key="s1", show_key="sk"),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key="s2", show_key="sk"),
        ]
        for row in rows:
            row["server_type"] = "emby"
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, {}), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["media_type"] == "show"
        assert items[0]["server_type"] == "emby"

    @pytest.mark.unit
    def test_absent_server_type_is_left_off_the_entry(self, monkeypatch):
        """
        The field is optional in the payload. Leaving it off rather than guessing lets
        the notifier apply its own Plex default in one place.
        """
        now = datetime.now(UTC)
        media = {SHOW_ID: {"id": SHOW_ID, "title": "Une série"}, "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID}}
        rows = [
            _episode("1", "ep-a", now, season_key="s1", show_key="sk"),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key="s2", show_key="sk"),
        ]
        for row in rows:
            row.pop("server_type")
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, {}), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["media_type"] == "show"
        assert "server_type" not in items[0]

    @pytest.mark.unit
    def test_season_entry_without_a_server_type(self, monkeypatch):
        """Same for a season built from a burst."""
        now = datetime.now(UTC)
        media = {SHOW_ID: {"id": SHOW_ID, "title": "Une série"}, "ep-a": {"id": "ep-a", "show_media_id": SHOW_ID}}
        children = {SHOW_ID: [{"id": SEASON2_ID, "season_number": 2}], SEASON2_ID: []}
        rows = [
            _episode("1", "ep-a", now, season_key=SEASON2_ID, show_key="sk"),
            _episode("2", "ep-b", now - timedelta(minutes=1), season_key=SEASON2_ID, show_key="sk"),
        ]
        for row in rows:
            row.pop("server_type")
        client = _client(FakeTransport([{"data": rows, "meta": {}}], media, children), monkeypatch)

        items = client.get_items_added_since(_cutoff())

        assert items[0]["media_type"] == "season"
        assert "server_type" not in items[0]


def _play(
    media_title="Un film",
    media_type="movie",
    started=None,
    duration_ms=3_600_000,
    username="alice",
    user_id="u-1",
    show_title=None,
    rating_key=None,
    grandparent_rating_key=None,
    year=None,
    server_type="plex",
    media_id=None,
    show_media_id=None,
    server_id=None,
):
    """Build a /history row in the shape Tracearr returns."""
    return {
        "id": f"chain-{media_title}-{started}",
        "media_type": media_type,
        "media_title": media_title,
        "show_title": show_title,
        "year": year,
        "duration_ms": duration_ms,
        "server_type": server_type,
        "server_id": server_id,
        "media_id": media_id,
        "show_media_id": show_media_id,
        "rating_key": rating_key,
        "grandparent_rating_key": grandparent_rating_key,
        "started_at": _iso(started or datetime.now(UTC)),
        "user": {"id": user_id, "username": username},
    }


class HistoryTransport:
    """Serves canned /history pages and records the query parameters seen."""

    def __init__(self, pages):
        self.pages = pages
        self.params_seen = []
        self.calls = []

    def __call__(self, url, headers=None, params=None, timeout=None):
        path = url.split("/api/v2/public", 1)[1]
        self.calls.append(path)
        self.params_seen.append(params or {})
        cursor = (params or {}).get("cursor")
        index = 0 if cursor is None else int(cursor)
        return _Response(self.pages[index])


def _page(rows, next_cursor=None):
    return {"data": rows, "meta": {"nextCursor": next_cursor, "pageSize": PAGE_SIZE}}


class TestPlayStats:
    """Tests for aggregating Tracearr's play history."""

    @pytest.mark.unit
    def test_window_is_pushed_to_the_api(self, monkeypatch):
        """The cutoff should travel as 'since', so Tracearr does the filtering."""
        transport = HistoryTransport([_page([_play()])])
        client = _client(transport, monkeypatch)
        cutoff = _cutoff()

        client.get_play_stats(cutoff)

        assert transport.calls == ["/history"]
        assert transport.params_seen[0]["since"] == _iso(cutoff)
        assert transport.params_seen[0]["pageSize"] == PAGE_SIZE

    @pytest.mark.unit
    def test_server_id_scopes_the_query(self, monkeypatch):
        """A multi-server instance should be narrowed to the configured server."""
        transport = HistoryTransport([_page([_play()])])
        client = _client(transport, monkeypatch, server_id="srv-1")

        client.get_play_stats(_cutoff())

        assert transport.params_seen[0]["server_id"] == "srv-1"

    @pytest.mark.unit
    def test_totals_count_every_play_and_its_watch_time(self, monkeypatch):
        """Totals should cover the whole window, not just the ranked entries."""
        rows = [_play(media_title=f"Film {index}", duration_ms=1_800_000) for index in range(8)]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["total_plays"] == 8
        assert stats["total_watch_time_ms"] == 8 * 1_800_000
        assert len(stats["top_titles"]) == PLAY_STATS_TOP_N

    @pytest.mark.unit
    def test_episodes_are_counted_under_their_show(self, monkeypatch):
        """A binged season should read as one entry rather than five episodes."""
        rows = [
            _play(
                media_title=f"Episode {index}",
                media_type="episode",
                show_title="House of the Dragon",
                grandparent_rating_key="2947",
                rating_key=str(3000 + index),
                duration_ms=2_400_000,
            )
            for index in range(4)
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["top_titles"] == [
            {
                "title": "House of the Dragon",
                "plays": 4,
                "watch_time_ms": 4 * 2_400_000,
                "rating_key": "2947",
                "server_type": "plex",
            }
        ]

    @pytest.mark.unit
    def test_movies_keep_their_own_title_and_year(self, monkeypatch):
        """A movie should be ranked under its own title, disambiguated by year."""
        rows = [_play(media_title="Dune", year=2021, rating_key="4242")]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["top_titles"][0]["title"] == "Dune (2021)"
        assert stats["top_titles"][0]["rating_key"] == "4242"

    @pytest.mark.unit
    def test_an_episode_without_a_show_title_stands_alone(self, monkeypatch):
        """Nothing to group by means the episode is ranked as itself."""
        rows = [_play(media_title="Un episode", media_type="episode", show_title=None)]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["top_titles"][0]["title"] == "Un episode"

    @pytest.mark.unit
    def test_viewers_are_ranked_by_plays(self, monkeypatch):
        """Top users should be ordered by play count, with their watch time."""
        rows = [
            _play(media_title="A", username="alice", user_id="u-1", duration_ms=600_000),
            _play(media_title="B", username="alice", user_id="u-1", duration_ms=600_000),
            _play(media_title="C", username="alex", user_id="u-2", duration_ms=1_200_000),
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["top_users"] == [
            {"username": "alice", "plays": 2, "watch_time_ms": 1_200_000},
            {"username": "alex", "plays": 1, "watch_time_ms": 1_200_000},
        ]

    @pytest.mark.unit
    def test_ties_break_on_watch_time_then_label(self, monkeypatch):
        """Equal play counts should still produce a stable order between runs."""
        rows = [
            _play(media_title="Zebra", duration_ms=600_000),
            _play(media_title="Alpha", duration_ms=600_000),
            _play(media_title="Beta", duration_ms=900_000),
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert [title["title"] for title in stats["top_titles"]] == ["Beta", "Alpha", "Zebra"]

    @pytest.mark.unit
    def test_a_nameless_viewer_is_reported_as_unknown(self, monkeypatch):
        """Tracearr can null every name field on the viewer block."""
        row = _play()
        row["user"] = {"id": None, "username": None}
        client = _client(HistoryTransport([_page([row])]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["top_users"][0]["username"] == "Unknown"

    @pytest.mark.unit
    def test_a_missing_viewer_block_is_tolerated(self, monkeypatch):
        """A row without a user at all should not sink the run."""
        row = _play()
        del row["user"]
        client = _client(HistoryTransport([_page([row])]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["top_users"][0]["username"] == "Unknown"

    @pytest.mark.unit
    def test_missing_and_negative_durations_count_as_nothing(self, monkeypatch):
        """A play still counts even when Tracearr reports no duration for it."""
        rows = [_play(media_title="A", duration_ms=None), _play(media_title="B", duration_ms=-5)]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["total_plays"] == 2
        assert stats["total_watch_time_ms"] == 0

    @pytest.mark.unit
    def test_an_empty_window_reports_zeroes(self, monkeypatch):
        """Nothing watched is a valid answer, not an error."""
        client = _client(HistoryTransport([_page([])]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats == {"top_titles": [], "top_users": [], "total_plays": 0, "total_watch_time_ms": 0}

    @pytest.mark.unit
    def test_pages_are_followed_to_the_end(self, monkeypatch):
        """The walk should continue while Tracearr hands back a cursor."""
        transport = HistoryTransport(
            [
                _page([_play(media_title="A")], next_cursor="1"),
                _page([_play(media_title="B")], next_cursor=None),
            ]
        )
        client = _client(transport, monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["total_plays"] == 2
        assert transport.params_seen[1]["cursor"] == "1"

    @pytest.mark.unit
    def test_paging_stops_at_the_page_cap(self, monkeypatch, caplog):
        """An endless cursor should be abandoned rather than paged forever."""
        transport = HistoryTransport([_page([_play()], next_cursor="0")] * (MAX_PAGES + 1))
        client = _client(transport, monkeypatch)
        caplog.set_level("WARNING")

        stats = client.get_play_stats(_cutoff())

        assert stats["total_plays"] == MAX_PAGES
        assert any("max pages" in record.message for record in caplog.records)

    @pytest.mark.unit
    def test_a_non_list_payload_is_rejected(self, monkeypatch):
        """A shape the client cannot read should fail loudly."""
        client = _client(HistoryTransport([{"data": {"nope": True}, "meta": {}}]), monkeypatch)

        with pytest.raises(ValueError, match="Expected 'data' to be a list"):
            client.get_play_stats(_cutoff())

    @pytest.mark.unit
    def test_a_malformed_row_is_rejected(self, monkeypatch):
        """A row missing the fields the digest needs should fail validation."""
        client = _client(HistoryTransport([_page([{"media_type": "movie"}])]), monkeypatch)

        with pytest.raises(ValueError, match="Unexpected Tracearr response shape"):
            client.get_play_stats(_cutoff())

    @pytest.mark.unit
    def test_the_client_satisfies_the_play_stats_capability(self, monkeypatch):
        """The app decides on the capability, so the client must advertise it."""
        client = _client(HistoryTransport([_page([])]), monkeypatch)

        assert isinstance(client, PlayStatsSource)

    @pytest.mark.unit
    def test_a_title_without_a_server_type_omits_it(self, monkeypatch):
        """No server type means no way to shape a link, so the key is left off."""
        rows = [_play(media_title="Dune", server_type=None, rating_key="4242")]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert "server_type" not in stats["top_titles"][0]

    @pytest.mark.unit
    def test_rows_past_the_cutoff_are_dropped(self, monkeypatch):
        """
        The window is enforced again on our side, not trusted to `since` alone.

        An unknown query parameter is usually dropped rather than refused, so a
        backend that stopped honouring `since` would quietly inflate every figure.
        """
        now = datetime.now(UTC)
        transport = HistoryTransport(
            [
                _page(
                    [
                        _play(media_title="Inside", started=now - timedelta(days=2)),
                        _play(media_title="Ancient", started=now - timedelta(days=90)),
                        _play(media_title="Never reached", started=now - timedelta(days=1)),
                    ],
                    next_cursor="1",
                ),
                _page([_play(media_title="Unvisited page")]),
            ]
        )
        client = _client(transport, monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["total_plays"] == 1
        assert stats["top_titles"][0]["title"] == "Inside"
        # The feed is newest first, so the first row past the cutoff ends the walk.
        assert transport.calls == ["/history"]

    @pytest.mark.unit
    def test_server_type_is_taken_from_whichever_row_carries_it(self, monkeypatch):
        """
        A bucket whose earliest play reports no server type would otherwise be linked
        as Plex, which is the default the notifier assumes.
        """
        rows = [
            _play(
                media_title="Un episode",
                media_type="episode",
                show_title="Severance",
                grandparent_rating_key="77",
                server_type=None,
                rating_key="78",
            ),
            _play(
                media_title="Un autre episode",
                media_type="episode",
                show_title="Severance",
                grandparent_rating_key="77",
                server_type="jellyfin",
                rating_key="79",
            ),
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        stats = client.get_play_stats(_cutoff())

        assert stats["top_titles"][0]["server_type"] == "jellyfin"
        assert stats["top_titles"][0]["rating_key"] == "77"

    @pytest.mark.unit
    @pytest.mark.parametrize(("preferred", "rating_key"), [("plex", "77"), ("jellyfin", "jf-show")])
    def test_a_show_watched_on_two_servers_is_one_line(self, monkeypatch, preferred, rating_key):
        """Plays add up, and the link's key and type both belong to the preferred server."""
        episode = {"media_type": "episode", "show_title": "Severance"}
        rows = [
            _play(**episode, server_type="jellyfin", grandparent_rating_key="jf-show", show_media_id=SHOW_ID),
            _play(**episode, server_type="plex", grandparent_rating_key="77", show_media_id=SHOW_ID),
            _play(**episode, server_type="plex", grandparent_rating_key="77", show_media_id=None),
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch, preferred_server_type=preferred)

        titles = client.get_play_stats(_cutoff())["top_titles"]

        assert len(titles) == 1
        assert titles[0]["plays"] == 3
        assert (titles[0]["server_type"], titles[0]["rating_key"]) == (preferred, rating_key)

    @pytest.mark.unit
    def test_episodes_without_a_show_title_do_not_merge_through_their_show_id(self, monkeypatch):
        """The line would carry one episode's title for the plays of several."""
        rows = [
            _play(media_title=f"Episode {n}", media_type="episode", media_id=f"ep-{n}", show_media_id=SHOW_ID)
            for n in (1, 2)
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)

        assert len(client.get_play_stats(_cutoff())["top_titles"]) == 2

    @pytest.mark.unit
    def test_one_rating_key_on_two_servers_is_two_titles(self, monkeypatch):
        """Plex numbers its items per server, so a key alone does not identify a title."""
        rows = [
            _play(media_title="Inception", rating_key="10", media_id="m-1", server_id="srv-a"),
            _play(media_title="Inception", rating_key="10", server_id="srv-a"),
            _play(media_title="Dune", rating_key="10", media_id="m-2", server_id="srv-b"),
            _play(media_title="Alien", rating_key="11", server_id="srv-a"),
            _play(media_title="Heat", rating_key="11", server_id="srv-b"),
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch)
        monkeypatch.setattr("src.tracearr_client.PLAY_STATS_TOP_N", 10)

        titles = client.get_play_stats(_cutoff())["top_titles"]

        assert {t["title"]: t["plays"] for t in titles} == {"Inception": 2, "Dune": 1, "Alien": 1, "Heat": 1}

    @pytest.mark.unit
    def test_the_link_comes_from_the_preferred_server_id(self, monkeypatch):
        """The type cannot choose between two Plex servers."""
        rows = [
            _play(media_title="Dune", rating_key=key, media_id="m-1", server_id=server)
            for key, server in (("10", "srv-a"), ("99", "srv-b"))
        ]
        client = _client(HistoryTransport([_page(rows)]), monkeypatch, preferred_server_id="srv-b")

        assert client.get_play_stats(_cutoff())["top_titles"][0]["rating_key"] == "99"


def _on(server_type, row, server_id=None):
    return {**row, "server_type": server_type, "server_id": server_id or f"srv-{server_type}"}


def _movie(rating_key, media_id, title="Inception"):
    return {
        "media_type": "movie",
        "title": title,
        "added_at": _iso(datetime.now(UTC) - timedelta(days=1)),
        "media_id": media_id,
        "rating_key": rating_key,
    }


class TestSeveralServers:
    """A title present on several servers is reported once."""

    @staticmethod
    def _items(monkeypatch, rows, preferred_server_type="plex", **kwargs):
        transport = FakeTransport(
            [{"data": rows, "meta": {}}], media={SHOW_ID: {"id": SHOW_ID, "title": "Severance", "year": 2022}}
        )
        client = _client(transport, monkeypatch, preferred_server_type=preferred_server_type, **kwargs)
        return client.get_items_added_since(_cutoff())

    @pytest.mark.unit
    @pytest.mark.parametrize(("preferred", "rating_key"), [("plex", "10"), ("jellyfin", "jf-10")])
    def test_a_shared_movie_is_kept_from_the_preferred_server(self, monkeypatch, preferred, rating_key):
        """The copy kept is the one the links can point at, whatever the feed order."""
        rows = [_on("jellyfin", _movie("jf-10", "m-1")), _on("plex", _movie("10", "m-1"))]

        items = self._items(monkeypatch, rows, preferred_server_type=preferred)

        assert [(i["server_type"], i["rating_key"]) for i in items] == [(preferred, rating_key)]

    @pytest.mark.unit
    def test_a_movie_on_one_server_only_is_kept(self, monkeypatch):
        """Being absent from the preferred server does not hide a title."""
        rows = [_on("jellyfin", _movie("jf-11", "m-2")), _on("plex", _movie("10", "m-1"))]

        assert {i["rating_key"] for i in self._items(monkeypatch, rows)} == {"jf-11", "10"}

    @pytest.mark.unit
    def test_unidentified_titles_are_never_merged(self, monkeypatch):
        """Without a canonical id there is nothing to tell two titles are the same."""
        rows = [_on("jellyfin", _movie("jf-10", None)), _on("plex", _movie("10", None))]

        assert len(self._items(monkeypatch, rows)) == 2

    @pytest.mark.unit
    def test_copies_on_the_same_server_are_left_alone(self, monkeypatch):
        """An HD and a 4K library on one server keep reporting as they did."""
        rows = [_on("plex", _movie("10", "m-1")), _on("plex", _movie("11", "m-1"))]

        assert len(self._items(monkeypatch, rows)) == 2

    @pytest.mark.unit
    def test_two_servers_of_the_same_type_are_merged(self, monkeypatch):
        """The server id settles it when the type cannot."""
        rows = [_on("plex", _movie("10", "m-1"), "srv-b"), _on("plex", _movie("99", "m-1"), "srv-a")]

        assert [i["rating_key"] for i in self._items(monkeypatch, rows)] == ["99"]

    @pytest.mark.unit
    def test_a_shared_season_is_one_entry_despite_the_other_servers_show_row(self, monkeypatch):
        """Only Jellyfin's show row is in the window; it must not resurface on its own."""
        now = datetime.now(UTC) - timedelta(days=1)
        show_row = {**_movie("jf-show", SHOW_ID, title="Severance"), "media_type": "show"}
        rows = [_on("jellyfin", show_row)]
        for n in (1, 2):
            added = now - timedelta(minutes=n)
            rows.append(_on("jellyfin", _episode(f"jf-{n}", f"ep-{n}", added, "jf-season", "jf-show")))
            rows.append(_on("plex", _episode(str(n), f"ep-{n}", added)))

        items = self._items(monkeypatch, rows)

        assert [(i["media_type"], i["server_type"], i["rating_key"]) for i in items] == [("season", "plex", "2982")]

    @pytest.mark.unit
    def test_the_other_servers_show_and_season_rows_are_covered_by_the_episodes(self, monkeypatch):
        """Jellyfin is preferred, yet the episodes in the window are Plex's: one entry, not three."""
        added = datetime.now(UTC) - timedelta(days=1)
        show = {**_movie("jf-show", SHOW_ID, title="Severance"), "media_type": "show"}
        season = {**_movie("jf-season", SEASON1_ID), "media_type": "season", "parent_rating_key": "jf-show"}
        rows = [_on("jellyfin", show), _on("jellyfin", season)]
        rows += [_on("plex", {**show, "rating_key": "2947"}), _on("plex", {**season, "rating_key": "2982"})]
        rows += [_on("plex", _episode(str(n), f"ep-{n}", added - timedelta(minutes=n))) for n in (1, 2)]

        items = self._items(monkeypatch, rows, preferred_server_type="jellyfin")

        assert [(i["media_type"], i["server_type"], i["rating_key"]) for i in items] == [("season", "plex", "2982")]

    @pytest.mark.unit
    def test_the_preferred_server_id_settles_two_servers_of_the_same_type(self, monkeypatch, caplog):
        """media_server_id names one Plex server, so the copy kept must be on that one."""
        rows = [_on("plex", _movie("10", "m-1"), "srv-b"), _on("plex", _movie("99", "m-1"), "srv-a")]

        items = self._items(monkeypatch, rows, preferred_server_id="srv-b")

        assert [i["rating_key"] for i in items] == ["10"]
        assert "tracearr_server_id" not in caplog.text

    @pytest.mark.unit
    @pytest.mark.parametrize("configured", [None, "typo"])
    def test_an_ambiguous_preferred_server_is_reported(self, monkeypatch, caplog, configured):
        """The ids are in the message, as they are what the setting expects."""
        rows = [_on("plex", _movie("10", "m-1"), "srv-b"), _on("plex", _movie("99", "m-1"), "srv-a")]

        self._items(monkeypatch, rows, preferred_server_id=configured)

        assert "srv-a, srv-b" in caplog.text

    @staticmethod
    def _season(server_type, numbers, start, gap_minutes=20, season=1):
        prefix = "jf-" if server_type == "jellyfin" else ""
        return [
            _on(
                server_type,
                _episode(
                    f"{prefix}{season}-{n}",
                    f"ep-{season}-{n}",
                    start + timedelta(minutes=gap_minutes * n),
                    f"{prefix}season-{season}",
                    f"{prefix}show",
                ),
            )
            for n in numbers
        ]

    @pytest.mark.unit
    def test_a_partly_shared_season_leaves_no_fragments(self, monkeypatch):
        """Episodes only Jellyfin has in the window belong to the season Plex announces."""
        start = datetime.now(UTC) - timedelta(days=1)
        rows = self._season("jellyfin", range(1, 11), start) + self._season("plex", range(4, 9), start)

        items = self._items(monkeypatch, rows)

        assert [(i["media_type"], i["rating_key"]) for i in items] == [("season", "season-1")]

    @pytest.mark.unit
    def test_the_fuller_entry_wins_over_the_preferred_server(self, monkeypatch):
        """Keeping Plex's lone episode would hide the rest of what Jellyfin received."""
        start = datetime.now(UTC) - timedelta(days=1)
        rows = self._season("jellyfin", range(1, 11), start) + self._season("plex", [4], start)

        items = self._items(monkeypatch, rows)

        assert [(i["media_type"], i["rating_key"]) for i in items] == [("season", "jf-season-1")]

    @pytest.mark.unit
    def test_a_burst_only_one_server_has_is_still_reported(self, monkeypatch):
        """A later episode missing from Plex is news, even if Plex announced its season."""
        start = datetime.now(UTC) - timedelta(days=3)
        rows = (
            self._season("plex", [1, 2], start)
            + self._season("jellyfin", [1, 2], start)
            + self._season("jellyfin", [3], start + timedelta(days=1))
        )

        items = self._items(monkeypatch, rows)

        assert [(i["media_type"], i["rating_key"]) for i in items] == [("episode", "jf-1-3"), ("season", "season-1")]


class TestTitlesReportedEarlier:
    """A copy landing on a second server after the first one's digest is not news."""

    @staticmethod
    def _copy(server_id, added_days_ago, removed_days_ago=None):
        now = datetime.now(UTC)
        removed = _iso(now - timedelta(days=removed_days_ago)) if removed_days_ago is not None else None
        return {"server_id": server_id, "added_at": _iso(now - timedelta(days=added_days_ago)), "removed_at": removed}

    @staticmethod
    def _transport(rows, availability, **kwargs):
        kwargs.setdefault("servers", ("srv-plex", "srv-jf"))
        return FakeTransport([{"data": rows, "meta": {}}], media={"m-1": {"availability": availability}}, **kwargs)

    def _items(self, monkeypatch, availability, **kwargs):
        rows = [_on("jellyfin", _movie("jf-10", "m-1"), "srv-jf")]
        return _client(self._transport(rows, availability, **kwargs), monkeypatch).get_items_added_since(_cutoff())

    @pytest.mark.unit
    def test_a_title_another_server_had_before_the_window_is_dropped(self, monkeypatch):
        assert self._items(monkeypatch, [self._copy("srv-plex", 30), self._copy("srv-jf", 1)]) == []

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "availability",
        [
            pytest.param([("srv-jf", 1, None)], id="on this server only"),
            pytest.param([("srv-jf", 30, None), ("srv-jf", 1, None)], id="an older copy on this same server"),
            pytest.param([("srv-plex", 30, 20), ("srv-jf", 1, None)], id="the other copy was gone before the window"),
            pytest.param([("srv-plex", 2, None), ("srv-jf", 1, None)], id="the other copy is as recent"),
        ],
    )
    def test_a_title_new_to_every_server_is_kept(self, monkeypatch, availability):
        items = self._items(monkeypatch, [self._copy(*copy) for copy in availability])

        assert [i["rating_key"] for i in items] == ["jf-10"]

    @pytest.mark.unit
    def test_a_row_that_names_no_server_is_kept(self, monkeypatch):
        """Nothing tells which of the copies is its own."""
        rows = [{**_movie("10", "m-1"), "server_type": "plex"}]
        transport = self._transport(rows, [self._copy("srv-jf", 30)])

        assert len(_client(transport, monkeypatch).get_items_added_since(_cutoff())) == 1

    @pytest.mark.unit
    def test_a_copy_removed_during_the_window_still_counts(self, monkeypatch):
        """A library moving from one server to another is not a week of new titles."""
        assert self._items(monkeypatch, [self._copy("srv-plex", 30, 2), self._copy("srv-jf", 1)]) == []

    @pytest.mark.unit
    def test_only_the_episodes_another_server_lacked_are_reported(self, monkeypatch):
        """Jellyfin catches up on a season: the two episodes Plex never had are the news."""
        added = datetime.now(UTC) - timedelta(days=1)
        rows = [
            _on("jellyfin", _episode(f"jf-{n}", f"ep-{n}", added, "jf-season", "jf-show"), "srv-jf") for n in (1, 2, 3)
        ]
        media = {"ep-1": {"availability": [self._copy("srv-plex", 30)]}}
        transport = FakeTransport([{"data": rows, "meta": {}}], media=media, servers=("srv-plex", "srv-jf"))

        items = _client(transport, monkeypatch).get_items_added_since(_cutoff())

        assert [(i["media_type"], i["rating_key"]) for i in items] == [("season", "jf-season")]
        assert "/media/ep-1" in transport.calls

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("servers", "client_kwargs"),
        [
            pytest.param(("srv-jf",), {}, id="a single server"),
            pytest.param(("srv-plex", "srv-jf"), {"server_id": "srv-jf"}, id="scoped to one server"),
        ],
    )
    def test_availability_is_not_looked_up_without_another_server(self, monkeypatch, servers, client_kwargs):
        rows = [_on("jellyfin", _movie("jf-10", "m-1"), "srv-jf")]
        transport = self._transport(rows, [self._copy("srv-plex", 30)], servers=servers)

        items = _client(transport, monkeypatch, **client_kwargs).get_items_added_since(_cutoff())

        assert len(items) == 1
        assert "/media/m-1" not in transport.calls

    @pytest.mark.unit
    def test_a_title_the_window_holds_on_both_servers_needs_no_lookup(self, monkeypatch):
        rows = [_on("jellyfin", _movie("jf-10", "m-1"), "srv-jf"), _on("plex", _movie("10", "m-1"), "srv-plex")]
        transport = self._transport(rows, [])

        items = _client(transport, monkeypatch).get_items_added_since(_cutoff())

        assert len(items) == 1
        assert "/media/m-1" not in transport.calls

    @pytest.mark.unit
    @pytest.mark.parametrize("failing", ["/servers", "/media/m-1"])
    def test_a_failed_lookup_keeps_the_title(self, monkeypatch, failing):
        """Announcing twice beats not announcing."""
        items = self._items(monkeypatch, [self._copy("srv-plex", 30)], fail_paths=(failing,))

        assert len(items) == 1

    @pytest.mark.unit
    def test_a_show_whose_episodes_were_reported_earlier_does_not_resurface(self, monkeypatch):
        """Plex catches up on a show Jellyfin has had for a month: its show and season rows are not news either."""
        added = datetime.now(UTC) - timedelta(days=1)
        rows = [_on("plex", _episode(str(n), f"ep-{n}", added), "srv-plex") for n in (1, 2)]
        for server_type, show_key, season_key in (("plex", "2947", "2982"), ("jellyfin", "jf-show", "jf-season")):
            show = {**_movie(show_key, SHOW_ID, title="Severance"), "media_type": "show"}
            season = {**_movie(season_key, SEASON1_ID), "media_type": "season", "parent_rating_key": show_key}
            rows += [_on(server_type, show), _on(server_type, season)]
        media = {f"ep-{n}": {"availability": [self._copy("srv-jellyfin", 30)]} for n in (1, 2)}
        transport = FakeTransport([{"data": rows, "meta": {}}], media=media, servers=("srv-plex", "srv-jellyfin"))

        assert _client(transport, monkeypatch).get_items_added_since(_cutoff()) == []

    @pytest.mark.unit
    def test_a_third_server_that_had_the_title_makes_both_new_copies_old_news(self, monkeypatch):
        rows = [_on("jellyfin", _movie("jf-10", "m-1"), "srv-jf"), _on("plex", _movie("10", "m-1"), "srv-plex")]
        transport = self._transport(rows, [self._copy("srv-plex-2", 30)], servers=("srv-plex", "srv-jf", "srv-plex-2"))

        assert _client(transport, monkeypatch).get_items_added_since(_cutoff()) == []

    @pytest.mark.unit
    def test_the_episodes_left_of_one_import_stay_one_entry(self, monkeypatch):
        """The first and last episodes are further apart than a burst allows once the others are gone."""
        start = datetime.now(UTC) - timedelta(days=1)
        gap = timedelta(seconds=BURST_GAP_SECONDS - 60)
        rows = [
            _on("jellyfin", _episode(f"jf-{n}", f"ep-{n}", start + n * gap, "jf-season", "jf-show"), "srv-jf")
            for n in range(4)
        ]
        media = {f"ep-{n}": {"availability": [self._copy("srv-plex", 30)]} for n in (1, 2)}
        transport = FakeTransport([{"data": rows, "meta": {}}], media=media, servers=("srv-plex", "srv-jf"))

        items = _client(transport, monkeypatch).get_items_added_since(_cutoff())

        assert [(i["media_type"], i["rating_key"]) for i in items] == [("season", "jf-season")]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "availability",
        [
            pytest.param(["srv-plex"], id="a copy that is not an object"),
            pytest.param([{"server_id": "srv-plex", "added_at": 1700000000}], id="a date that is not text"),
            pytest.param([{"server_id": "srv-plex", "added_at": "2020-01-01T00:00:00"}], id="a date without an offset"),
        ],
    )
    def test_an_unreadable_availability_keeps_the_title(self, monkeypatch, availability):
        assert len(self._items(monkeypatch, availability)) == 1

    @pytest.mark.unit
    def test_too_many_titles_to_check_are_all_kept(self, monkeypatch, caplog):
        monkeypatch.setattr("src.tracearr_client.MAX_AVAILABILITY_LOOKUPS", 1)
        rows = [_on("jellyfin", _movie(f"jf-{n}", f"m-{n}"), "srv-jf") for n in (1, 2)]
        transport = self._transport(rows, [self._copy("srv-plex", 30)])

        items = _client(transport, monkeypatch).get_items_added_since(_cutoff())

        assert len(items) == 2
        assert "/media/m-1" not in transport.calls
        assert "may be reported again" in caplog.text


class TestRateLimit:
    """Tracearr allows a key 240 requests a minute, which a large import can exceed."""

    @staticmethod
    def _limited(headers):
        response = requests.Response()
        response.status_code = 429
        response.headers.update(headers)
        return requests.HTTPError("429 Client Error", response=response)

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("headers", "waited"),
        [
            pytest.param({"Retry-After": "37"}, [37], id="as long as asked"),
            pytest.param({"Retry-After": "3600"}, [120], id="capped"),
            pytest.param({"Retry-After": "soon"}, [1], id="unreadable, so the usual backoff"),
            pytest.param({}, [1], id="unsaid, so the usual backoff"),
        ],
    )
    def test_a_rate_limited_request_waits_before_its_retry(self, monkeypatch, headers, waited):
        transport = FakeTransport([{"data": [], "meta": {}}])
        answers = iter([self._limited(headers)])

        def limited_once(*args, **kwargs):
            error = next(answers, None)
            if error:
                raise error
            return transport(*args, **kwargs)

        client = _client(limited_once, monkeypatch)
        sleeps = []
        monkeypatch.setattr("src.tracearr_client.time.sleep", sleeps.append)

        assert client.get_items_added_since(_cutoff()) == []
        assert sleeps == waited
