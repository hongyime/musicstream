"""F2: opt-in slskd (Soulseek) fallback — mocked client only, no network."""
from __future__ import annotations

from types import SimpleNamespace

from src.ingestion.slskd import SlskdTier


def _track(**kw):
    base = dict(id=7, title="Rare Song", artist="Obscure Band", duration_ms=200_000)
    base.update(kw)
    return SimpleNamespace(**base)


class FakeClient:
    def __init__(self, responses, transfer_states, complete_after=1):
        self.responses = responses
        self.transfer_states = list(transfer_states)
        self.complete_after = complete_after
        self.calls: list[tuple] = []
        self._polls = 0

    def start_search(self, text):
        self.calls.append(("search", text))
        return "s1"

    def search_complete(self, search_id):
        self._polls += 1
        return self._polls >= self.complete_after

    def search_responses(self, search_id):
        return self.responses

    def enqueue(self, username, filename, size):
        self.calls.append(("enqueue", username, filename))

    def transfer_state(self, username, filename):
        return self.transfer_states.pop(0) if len(self.transfer_states) > 1 else self.transfer_states[0]


RESPONSES = [
    {"username": "u1", "files": [
        {"filename": "music\\Obscure Band\\Rare Song (live).mp3", "size": 9_000_000, "length": 260, "bitRate": 320},
        {"filename": "music\\Obscure Band\\Rare Song.mp3", "size": 8_000_000, "length": 202, "bitRate": 320},
    ]},
    {"username": "u2", "files": [
        {"filename": "Obscure Band - Rare Song.flac", "size": 30_000_000, "length": 198},
        {"filename": "cover.jpg", "size": 100_000},
    ]},
]


def _tier(client, tmp_path, enabled=True):
    return SlskdTier(client=client, enabled=enabled, downloads_dir=str(tmp_path),
                     search_timeout_s=1, transfer_timeout_s=1, poll_s=0)


def test_disabled_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.delenv("ENABLE_SLSKD", raising=False)
    client = FakeClient(RESPONSES, ["Completed, Succeeded"])
    tier = SlskdTier(client=client, downloads_dir=str(tmp_path))
    assert tier.fetch(_track()) is None
    assert client.calls == []


def test_search_enqueue_poll_prefers_duration_matched_lossless(tmp_path):
    (tmp_path / "Obscure Band - Rare Song.flac").write_bytes(b"flac")
    client = FakeClient(RESPONSES, ["InProgress", "Completed, Succeeded"], complete_after=2)
    path = _tier(client, tmp_path).fetch(_track())
    assert path == str(tmp_path / "Obscure Band - Rare Song.flac")
    assert client.calls[0] == ("search", "Obscure Band Rare Song")
    assert client.calls[1] == ("enqueue", "u2", "Obscure Band - Rare Song.flac")


def test_rejects_candidates_outside_duration_tolerance(tmp_path):
    only_wrong = [{"username": "u1", "files": [
        {"filename": "Rare Song.mp3", "size": 9_000_000, "length": 260, "bitRate": 320},
        {"filename": "Rare Song unknown.mp3", "size": 9_000_000, "bitRate": 320},
    ]}]
    client = FakeClient(only_wrong, ["Completed, Succeeded"])
    assert _tier(client, tmp_path).fetch(_track()) is None
    assert [c[0] for c in client.calls] == ["search"]


def test_transfer_timeout_is_graceful(tmp_path):
    client = FakeClient(RESPONSES, ["Queued, Remotely"])
    assert _tier(client, tmp_path).fetch(_track()) is None


def test_failed_transfer_returns_none(tmp_path):
    client = FakeClient(RESPONSES, ["Completed, Errored"])
    assert _tier(client, tmp_path).fetch(_track()) is None
