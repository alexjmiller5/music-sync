from core import new_songs
from core.model import Song

T1, T2, T3, T4 = (f"2026-10-0{d}T00:00:00.000Z" for d in (1, 2, 3, 4))
T0 = "2026-09-30T00:00:00.000Z"


def song(isrc, **kw):
    return Song(isrc, kw.pop("liked", 0), kw.pop("liked_at", None), T1, **kw)


def held(songs, cap=10, curated_at=None, kind="inbox", rule=None):
    """What the view puts in New songs (or, with kind smart, a match-all smart playlist)."""
    from core import rules
    from core.model import Membership, Mirror, Playlist

    playlists = {
        "P": Playlist("P", "p", kind, {"v": 1} if kind == "smart" else rule, None, None, 1, None),
        "CU": Playlist("CU", "mine", "curated", None, None, None, 1, None),
    }
    members = {
        ("CU", i): Membership("CU", i, "t", at, None) for i, at in (curated_at or {}).items()
    }
    m = Mirror(songs, playlists, members, [], set())
    return rules.ranked(m, {}, inbox_cap=cap, routable=set(songs))["P"]


def test_a_song_comes_your_way_at_its_shazam_or_find_and_only_otherwise_at_its_like():
    assert new_songs.came_at(song("A")) is None
    assert new_songs.came_at(song("A", shazam_last_at=T2)) == T2
    assert new_songs.came_at(song("A", liked=1, liked_at=T3)) == T3
    # A like never moves a Shazamed or found song: the like after a Shazam is Music
    # Sync's own, made at delivery, and a later one only confirms the song.
    assert new_songs.came_at(song("A", liked=1, liked_at=T3, shazam_last_at=T2)) == T2
    assert new_songs.came_at(song("A", liked=1, liked_at=T3, found_at=T2)) == T2
    # An unliked song's old like time does not count.
    assert new_songs.came_at(song("A", liked=0, liked_at=T3)) is None
    # A Shazam and a find interleave by time: a re-Shazam or a hand-add resurfaces it.
    assert new_songs.came_at(song("A", found_at=T4, shazam_last_at=T2)) == T4
    assert new_songs.came_at(song("A", found_at=T1, shazam_last_at=T2)) == T2
    # Offsets compare by instant, not text.
    assert new_songs.came_at(
        song("A", found_at="2026-10-03T22:00:00-04:00", shazam_last_at=T3)
    ) == ("2026-10-03T22:00:00-04:00")


def test_shazams_delivered_late_stand_in_listening_order_not_like_order():
    # Heard A then B; both delivered later, B first, so A's automatic like is the later.
    songs = {
        "A": song("A", liked=1, liked_at=T4, shazam_last_at=T1),
        "B": song("B", liked=1, liked_at=T3, shazam_last_at=T2),
    }
    assert held(songs) == ["B", "A"]
    assert held(songs, kind="smart") == ["B", "A"]


def test_ranking_interleaves_likes_and_shazams_newest_first_and_caps():
    songs = {
        "LIKED": song("LIKED", liked=1, liked_at=T2),
        "SHAZAM": song("SHAZAM", shazam_last_at=T3),
        "FOUND": song("FOUND", found_at=T1),
        "NONE": song("NONE"),
    }
    assert held(songs) == ["SHAZAM", "LIKED", "FOUND"]
    assert held(songs, cap=2) == ["SHAZAM", "LIKED"]
    # The size written on New songs itself wins over the app default.
    assert held(songs, cap=2, rule={"v": 1, "latest_arrivals": 1}) == ["SHAZAM"]


def test_a_song_removed_from_new_songs_stays_out_until_it_comes_your_way_again():
    songs = {"A": song("A", shazam_last_at=T2), "B": song("B", shazam_last_at=T1)}
    songs["A"].new_songs_left_at = T3
    assert held(songs) == ["B"]
    songs["A"].liked, songs["A"].liked_at = 1, T4  # a like does not bring a Shazam back
    assert held(songs) == ["B"]
    songs["A"].shazam_last_at = T4  # Shazamed again after it was removed
    assert held(songs) == ["A", "B"]
    songs["C"] = song("C", liked=1, liked_at=T1)
    songs["C"].new_songs_left_at = T2
    assert held(songs) == ["A", "B"]
    songs["C"].liked_at = T3  # a song you only liked comes back when liked again
    assert held(songs) == ["A", "C", "B"]


def apply(current, ops):
    out = list(current)
    for op in ops:
        if op[0] == "remove":
            out = [u for u in out if u not in op[1]]
        elif op[0] == "move":
            _, start, before = op
            out.insert(before, out.pop(start))
        elif op[0] == "add":
            _, uri, position = op
            out.insert(position, uri)
    return out


def test_edits_reach_the_desired_order_with_few_operations():
    current = ["b", "c", "d", "x"]
    desired = ["a", "b", "c", "d"]  # a new song on top, the oldest falls off
    ops = new_songs.edits(current, desired)
    assert apply(current, ops) == desired
    assert ops == [("remove", ["x"]), ("add", "a", 0)]
    # A song that came your way again moves up, nothing else changes.
    ops = new_songs.edits(["a", "b", "c"], ["c", "a", "b"])
    assert ops == [("move", 2, 0)] and apply(["a", "b", "c"], ops) == ["c", "a", "b"]
    # A song placed by its listening time lands in the middle.
    ops = new_songs.edits(["a", "c"], ["a", "b", "c"])
    assert ops == [("add", "b", 1)]
    assert new_songs.edits(["a", "b"], ["a", "b"]) == []


def test_edits_reach_any_order():
    import itertools

    for current in itertools.permutations("abcd"):
        for desired in (list("dcba"), list("eadb"), list("e"), []):
            assert apply(list(current), new_songs.edits(list(current), desired)) == desired


def test_history_finds_songs_you_first_added_to_a_curated_playlist_or_new_songs():
    from core.model import Membership, Playlist

    playlists = {
        "CU": Playlist("CU", "mood", "curated", None, None, None, 1, None),
        "IN": Playlist("IN", "new songs", "inbox", None, None, None, 1, None),
        "SM": Playlist("SM", "pop", "smart", None, None, None, 1, None),
    }
    edges = [
        {"from_kind": "playlist", "from_ref": "CU", "to_ref": "A", "detail": {"created_row": 1}},
        {"from_kind": "playlist", "from_ref": "IN", "to_ref": "B", "detail": '{"created_row": 1}'},
        {"from_kind": "playlist", "from_ref": "SM", "to_ref": "C", "detail": {"created_row": 1}},
        {"from_kind": "playlist", "from_ref": "CU", "to_ref": "D", "detail": {"created_row": 0}},
        {"from_kind": "like", "from_ref": "liked", "to_ref": "E", "detail": {"created_row": 1}},
        {"from_kind": "playlist", "from_ref": "CU", "to_ref": "F", "detail": {"created_row": 1}},
    ]
    added = {
        ("CU", "A"): "2025-01-02T03:04:05Z",
        ("IN", "B"): "2026-10-01T00:00:00.000Z",
        ("SM", "C"): T1,
        ("CU", "D"): T1,
        ("CU", "F"): T1,
    }
    memberships = [Membership(p, i, "t", at, None) for (p, i), at in added.items()]
    # A was also added to a second curated playlist earlier, now removed: the
    # earliest curated add (Spotify's own date) wins.
    playlists["CU2"] = Playlist("CU2", "older", "curated", None, None, None, 1, None)
    memberships.append(Membership("CU2", "A", "t", "2024-06-01T00:00:00.000Z", T1))
    songs = {i: song(i) for i in "ABCDEF"}
    songs["F"].found_at = T0  # already set, earlier than its curated add: left alone
    songs["B"].found_at = "2026-10-05T00:00:00.000Z"  # later than its first add: moved back
    assert new_songs.found_from_history(songs, playlists, memberships, edges) == {
        "A": "2024-06-01T00:00:00.000Z",
        "B": "2026-10-01T00:00:00.000Z",
    }


def test_a_like_of_a_song_already_in_a_curated_playlist_is_not_when_it_came_your_way():
    # Music Sync likes curated songs itself (and the rollout liked them in bulk):
    # such a like is not a song coming your way; its curated add is.
    s = song("A", liked=1, liked_at=T3)
    assert new_songs.came_at(s, curated_at=T2) is None
    assert new_songs.came_at(s, curated_at=T4) == T3  # liked first, curated later
    assert new_songs.came_at(s) == T3
    songs = {"A": s, "B": song("B", shazam_last_at=T2)}
    assert held(songs, curated_at={"A": T2}) == ["B"]
    assert held(songs, curated_at={"A": T4}) == ["A", "B"]


def test_a_smart_playlist_orders_every_song_newest_first_untimed_last():
    songs = {
        "LIKED": song("LIKED", liked=1, liked_at=T2),
        "SHAZAM": song("SHAZAM", liked=1, shazam_last_at=T3),
        "CURATED": song("CURATED", liked=1, liked_at=T4),  # liked by Music Sync: untimed
        "NEWER": Song("NEWER", 1, None, T2),
        "OLDER_B": Song("OLDER_B", 1, None, T1),
        "OLDER_A": Song("OLDER_A", 1, None, T1),
    }
    # Untimed songs follow, newest first_seen first, then ISRC: a stable order.
    assert held(songs, curated_at={"CURATED": T0}, kind="smart") == [
        "SHAZAM",
        "LIKED",
        "NEWER",
        "CURATED",
        "OLDER_A",
        "OLDER_B",
    ]
