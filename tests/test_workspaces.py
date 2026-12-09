"""Workspaces: whose Spotify and Soma a capture or reconcile uses."""

import gzip
import json

import pytest

from core import archive, workspaces


@pytest.fixture
def objects(monkeypatch):
    stored = {}
    monkeypatch.setattr(workspaces.archive, "get", lambda settings, key: stored.get(key))
    monkeypatch.setattr(
        workspaces.archive, "put", lambda settings, key, value: stored.__setitem__(key, value)
    )
    return stored


def test_default_workspace_is_the_env_configuration(settings, objects):
    s = workspaces.settings_for(settings, "default")
    assert s.workspace == "default"
    assert s.spotify_refresh_token == settings.spotify_refresh_token


def test_a_workspace_overrides_only_the_per_user_fields(settings, objects):
    workspaces.save(
        settings,
        "friend",
        spotify_refresh_token="friend-rt",
        soma_hub_url="https://friend.hub",
        inbox_cap="50",
    )
    s = workspaces.settings_for(settings, "friend")
    assert (s.workspace, s.spotify_refresh_token, s.soma_hub_url, s.inbox_cap) == (
        "friend",
        "friend-rt",
        "https://friend.hub",
        50,
    )
    assert s.spotify_client_id == settings.spotify_client_id  # the app's own Spotify app
    assert s.r2_bucket == settings.r2_bucket  # the app's own state bucket


def test_app_fields_and_unknown_names_are_refused(settings, objects):
    with pytest.raises(workspaces.InvalidWorkspace, match="spotify_client_secret"):
        workspaces.save(settings, "friend", spotify_client_secret="x")
    with pytest.raises(workspaces.InvalidWorkspace):
        workspaces.save(settings, "Bad Id", spotify_market="GB")


def test_unknown_workspace_is_an_error(settings, objects):
    with pytest.raises(workspaces.UnknownWorkspace):
        workspaces.settings_for(settings, "ghost")


def test_ids_and_summary_never_show_secret_values(settings, objects):
    workspaces.save(settings, "friend", spotify_refresh_token="secret-rt", spotify_market="GB")
    assert workspaces.ids(settings) == ["default", "friend"]
    summary = workspaces.summary(settings, "friend")
    assert "secret-rt" not in json.dumps(summary)
    assert summary["set"] == ["spotify_market", "spotify_refresh_token"]
    assert summary["spotify_market"] == "GB"


def test_reconcile_gate(settings, objects, monkeypatch):
    monkeypatch.setenv("RECONCILE_ENABLED", "1")
    assert workspaces.reconcile_enabled(workspaces.settings_for(settings, "default"))
    workspaces.save(settings, "friend", spotify_market="GB")
    assert not workspaces.reconcile_enabled(workspaces.settings_for(settings, "friend"))
    workspaces.save(settings, "friend", reconcile_enabled="true")
    assert workspaces.reconcile_enabled(workspaces.settings_for(settings, "friend"))


def test_pending_reconcile_state_is_per_workspace(settings, objects):
    assert archive.pending_key(workspaces.settings_for(settings, "default")) == archive.PENDING_KEY
    workspaces.save(settings, "friend", spotify_market="GB")
    assert archive.pending_key(workspaces.settings_for(settings, "friend")) == (
        "music-sync/workspaces/friend/pending-reconcile.json.gz"
    )


def test_registry_is_one_gzipped_json_object_with_secrets_encrypted(settings, objects):
    workspaces.save(settings, "friend", soma_hub_token="hub-secret", spotify_market="GB")
    stored = json.loads(gzip.decompress(objects[workspaces.REGISTRY_KEY]))
    assert stored["friend"]["spotify_market"] == "GB"
    assert stored["friend"]["soma_hub_token"].startswith("fernet:")
    assert b"hub-secret" not in gzip.decompress(objects[workspaces.REGISTRY_KEY])
    assert workspaces.settings_for(settings, "friend").soma_hub_token == "hub-secret"


def test_legacy_plaintext_secrets_still_load_and_the_next_save_encrypts_them(settings, objects):
    legacy = {"friend": {"soma_hub_token": "plain-hub", "spotify_refresh_token": "plain-rt"}}
    objects[workspaces.REGISTRY_KEY] = gzip.compress(json.dumps(legacy).encode())
    assert workspaces.settings_for(settings, "friend").soma_hub_token == "plain-hub"
    workspaces.save(settings, "other", spotify_market="GB")
    raw = gzip.decompress(objects[workspaces.REGISTRY_KEY])
    assert b"plain-hub" not in raw and b"plain-rt" not in raw
    assert workspaces.settings_for(settings, "friend").spotify_refresh_token == "plain-rt"


def test_secrets_are_never_stored_without_a_key(settings, objects):
    keyless = settings.model_copy(update={"workspace_secret_key": ""})
    with pytest.raises(workspaces.InvalidWorkspace, match="WORKSPACE_SECRET_KEY"):
        workspaces.save(keyless, "friend", soma_hub_token="t")
    assert workspaces.REGISTRY_KEY not in objects
    workspaces.save(keyless, "friend", spotify_market="GB")  # no secret, no key needed
    assert workspaces.summary(keyless, "friend")["spotify_market"] == "GB"


def test_default_record_overrides_env_field_by_field(settings, objects):
    workspaces.save(settings, "default", spotify_refresh_token="regranted")
    s = workspaces.settings_for(settings, "default")
    assert s.spotify_refresh_token == "regranted" and s.soma_hub_url == settings.soma_hub_url
    assert workspaces.ids(settings) == ["default"]


def test_remove_deletes_only_non_default_records(settings, objects):
    workspaces.save(settings, "friend", spotify_market="GB")
    assert workspaces.remove(settings, "friend") is True
    assert workspaces.remove(settings, "friend") is False
    assert workspaces.remove(settings, "default") is False
    with pytest.raises(workspaces.UnknownWorkspace):
        workspaces.settings_for(settings, "friend")


def test_flag_task_binding_roundtrips_through_workspace(settings, objects):
    binding = {"table": "items", "title": "Flags", "columns": {"notes": "body"}}
    workspaces.save(settings, "friend", flags_task_config=json.dumps(binding))
    loaded = workspaces.settings_for(settings, "friend")
    assert loaded.flags_task_config == binding
    workspaces.save(settings, "friend", flags_task_config=None)
    assert workspaces.settings_for(settings, "friend").flags_task_config is None


def test_retired_workspace_fields_stay_opaque_and_do_not_appear_in_admin(settings, objects):
    retired = {
        "notion_token": "fernet:old-key-ciphertext",
        "notion_tasks_data_source_id": "old-table",
        "notion_project_page_id": "old-project",
    }
    record = {**retired, "spotify_market": "GB"}
    objects[workspaces.REGISTRY_KEY] = gzip.compress(json.dumps({"friend": record}).encode())

    assert workspaces.settings_for(settings, "friend").spotify_market == "GB"
    assert workspaces.summary(settings, "friend") == {
        "workspace": "friend",
        "set": ["spotify_market"],
        "spotify_market": "GB",
    }
    with pytest.raises(workspaces.InvalidWorkspace, match="notion_token"):
        workspaces.save(settings, "friend", notion_token="new")
    workspaces.save(settings, "friend", spotify_market="US")

    stored = json.loads(gzip.decompress(objects[workspaces.REGISTRY_KEY]))
    assert stored["friend"] == {**retired, "spotify_market": "US"}


def test_quick_likes_is_opt_in_and_false_is_not_truthy(settings, monkeypatch):
    from core import workspaces

    registry = {}
    monkeypatch.setattr(workspaces, "_registry", lambda s: registry)
    monkeypatch.setattr(workspaces, "_write", lambda s, r: registry.update(r))
    assert workspaces.settings_for(settings, "default").quick_likes_enabled is False
    workspaces.save(settings, "default", quick_likes_enabled="true")
    assert workspaces.settings_for(settings, "default").quick_likes_enabled is True
    workspaces.save(settings, "default", quick_likes_enabled="false")
    assert workspaces.settings_for(settings, "default").quick_likes_enabled is False


def test_operator_check_likes_uses_read_only_runtime_operation(monkeypatch, capsys):
    import modal
    import runpy
    from types import SimpleNamespace

    calls = []
    monkeypatch.setattr(
        modal.Function,
        "from_name",
        lambda *a: SimpleNamespace(remote=lambda *a: calls.append(a) or {"valid": True}),
    )
    cli = runpy.run_path("scripts/workspace.py")
    assert cli["main"](["check-likes", "default"]) == 0
    assert calls == [("quick_likes", {"workspace": "default", "dry_run": True})]


def test_playback_preference_workspace_is_opt_in_and_cannot_change_during_recovery(
    settings, objects
):
    pair = dict(
        playlist_id="target",
        recognized_isrc="USZZZ1012345",
        preferred_isrc="USZZZ1012346",
        preferred_track_id="albumTrack",
    )
    assert not workspaces.settings_for(settings, "default").playback_preferences
    workspaces.save(settings, "default", playback_preferences=json.dumps([pair]))
    stored = workspaces.settings_for(settings, "default").playback_preferences
    assert [value.model_dump() for value in stored] == [pair]
    with pytest.raises(ValueError, match="one-to-one"):
        workspaces.save(settings, "default", playback_preferences=[pair, pair])
    current = workspaces.settings_for(settings, "default")
    pending_key = archive.pending_key(current)
    objects[pending_key] = gzip.compress(b'{"operations":[{}]}')
    with pytest.raises(workspaces.InvalidWorkspace, match="pending recovery"):
        workspaces.save(settings, "default", playback_preferences="[]")
    assert workspaces.settings_for(settings, "default").playback_preferences == stored
    objects[pending_key] = gzip.compress(b"null")
    workspaces.save(settings, "default", playback_preferences="[]")
    assert not workspaces.settings_for(settings, "default").playback_preferences
