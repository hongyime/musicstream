"""E: disk-library reconciliation & orphan/duplicate governance."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.models import Track, TrackStatus
from tests.audio_fixtures import write_mp3


def _track(session, uri, **kw) -> Track:
    kw.setdefault("status", TrackStatus.PENDING.value)
    t = Track(spotify_uri=uri, **kw)
    session.add(t)
    session.flush()
    return t


@pytest.fixture
def library(tmp_path, session):
    media = tmp_path / "media"
    # Valid, unowned copy of a pending track (album folder differs from canonical).
    good = write_mp3(media / "Band" / "Old Album" / "03 - Good Song.mp3",
                     seconds=180, title="Good Song", artist="Band")
    # 597 KB stub: right name, wrong length.
    stub = write_mp3(media / "Band" / "Old Album" / "04 - Stub Song.mp3",
                     seconds=180, title="Stub Song", artist="Band", max_bytes=597_000 - 200)
    # Owned file + an exact duplicate quarantine copy + a distinct one.
    owned = write_mp3(media / "Band" / "LP" / "01 - Owned.mp3", seconds=120, title="Owned", artist="Band")
    dup = owned.with_name(owned.name + ".orphan-123")
    dup.write_bytes(owned.read_bytes())
    distinct = owned.with_name(owned.name + ".orphan-456")
    distinct.write_bytes(owned.read_bytes() + b"different")

    good_t = _track(session, "spotify:track:good", title="Good Song", artist="Band",
                    album="New Album", duration_ms=180_000)
    stub_t = _track(session, "spotify:track:stub", title="Stub Song", artist="Band",
                    album="New Album", duration_ms=180_000)
    owned_t = _track(session, "spotify:track:owned", title="Owned", artist="Band", album="LP",
                     duration_ms=120_000, file_path=str(owned), status=TrackStatus.DOWNLOADED.value)
    session.commit()
    return dict(media=media, good=good, stub=stub, owned=owned, dup=dup, distinct=distinct,
                good_id=good_t.id, stub_id=stub_t.id, owned_id=owned_t.id)


def _snapshot(root: Path) -> dict[str, tuple[int, float]]:
    return {str(p): (p.stat().st_size, p.stat().st_mtime) for p in root.rglob("*") if p.is_file()}


def test_dry_run_mutates_nothing(session, library):
    from src.services.reconcile import reconcile_disk

    before = _snapshot(library["media"])
    report = reconcile_disk(session, str(library["media"]), dry_run=True)
    session.expire_all()

    assert _snapshot(library["media"]) == before
    assert session.get(Track, library["good_id"]).file_path is None
    assert report["dry_run"] is True
    assert report["would_link"] == 1
    assert report["linked"] == 0
    assert report["rejected"] == 1
    assert report["duplicate_orphans"] == 1
    assert report["reclaimable_bytes"] == library["dup"].stat().st_size
    assert report["reclaimable_gb"] >= 0


def test_apply_adopts_only_valid_file_and_deletes_only_exact_duplicate(session, library):
    from src.services.reconcile import reconcile_disk

    report = reconcile_disk(session, str(library["media"]), dry_run=False)
    session.expire_all()

    good = session.get(Track, library["good_id"])
    assert good.file_path == str(library["good"])
    assert good.status == TrackStatus.DOWNLOADED.value
    assert good.file_sha256 and good.file_size_bytes == library["good"].stat().st_size
    assert good.download_method == "disk_reconcile"
    assert session.get(Track, library["stub_id"]).file_path is None
    assert library["stub"].exists()
    assert not library["dup"].exists()
    assert library["distinct"].exists()
    assert library["owned"].exists()
    assert report["linked"] == 1 and report["deleted_orphans"] == 1


def test_streams_db_rows_in_keyset_chunks(session, library, query_counter):
    from src.services.reconcile import reconcile_disk

    for i in range(5):
        _track(session, f"spotify:track:extra{i}", title=f"Nope {i}", artist="Nobody")
    session.commit()
    with query_counter(session.get_bind()) as queries:
        reconcile_disk(session, str(library["media"]), dry_run=True, chunk_size=2)
    keyset = [q for q in queries if "FROM tracks" in q and "tracks.id >" in q]
    assert len(keyset) >= 3, "pending rows must be paged with Track.id > last_id"
    assert all("LIMIT" in q for q in keyset)


def _run_endpoint(daemon, **kw):
    import asyncio

    async def main():
        resp = await daemon.reconcile_disk_endpoint(**kw)
        if resp.data and resp.data.get("job_id"):
            await daemon._manual_jobs[resp.data["job_id"]]["task"]
            return resp, daemon._manual_jobs[resp.data["job_id"]]
        return resp, None

    return asyncio.run(main())


def test_reconcile_disk_endpoint_runs_a_dry_run_background_job(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    os.environ.setdefault("SKIP_BACKGROUND_STARTUP", "1")
    import src.daemon as daemon
    from src.services import reconcile

    seen = {}

    def fake(session, media_root, *, dry_run=True, chunk_size=1000):
        seen.update(media_root=media_root, dry_run=dry_run, locked=daemon._RECONCILE_LOCK.locked())
        return {"dry_run": dry_run, "would_link": 3}

    @contextmanager
    def fake_session():
        yield MagicMock()

    monkeypatch.setattr(reconcile, "reconcile_disk", fake)
    monkeypatch.setattr("src.db.get_session", fake_session)
    monkeypatch.setattr(daemon, "MEDIA_DIR", tmp_path)

    resp, job = _run_endpoint(daemon)
    assert resp.data["kind"] == "reconcile_disk" and resp.data["status_url"].endswith(resp.data["job_id"])
    assert job["status"] == "completed" and job["result"] == {"dry_run": True, "would_link": 3}
    assert seen == {"media_root": str(tmp_path), "dry_run": True, "locked": True}
    assert not daemon._RECONCILE_LOCK.locked(), "lock must be released when the job ends"
    route = next(r for r in daemon.app.routes if getattr(r, "path", "") == "/api/musicstream/reconcile-disk")
    assert "POST" in route.methods


def test_downloading_tracks_are_never_adopted(session, library):
    from src.services.reconcile import reconcile_disk

    t = session.get(Track, library["good_id"])
    t.status = TrackStatus.DOWNLOADING.value
    session.commit()
    report = reconcile_disk(session, str(library["media"]), dry_run=False)
    session.expire_all()
    assert report["linked"] == 0
    assert session.get(Track, library["good_id"]).file_path is None


def test_reconcile_endpoint_rejects_concurrent_runs(monkeypatch):
    import os
    os.environ.setdefault("SKIP_BACKGROUND_STARTUP", "1")
    import src.daemon as daemon

    assert daemon._RECONCILE_LOCK.acquire(blocking=False)
    try:
        resp, job = _run_endpoint(daemon, dry_run=False)
    finally:
        daemon._RECONCILE_LOCK.release()
    assert job is None
    assert resp.data is None and "already running" in resp.error


def test_owned_checks_do_not_query_per_candidate(session, library, query_counter):
    """1M pending rows sharing artist/title with owned files must not cost one
    `file_path = ?` query each (2026-12-03 soak: >2 h dry run)."""
    from src.services.reconcile import reconcile_disk

    for i in range(30):
        _track(session, f"spotify:track:dupe{i}", title="Owned", artist="Band", album=f"Comp {i}",
               duration_ms=120_000)
    session.commit()
    with query_counter(session.get_bind()) as queries:
        report = reconcile_disk(session, str(library["media"]), dry_run=True, chunk_size=10)
    per_path = [q for q in queries if "tracks.file_path =" in q]
    assert per_path == []
    assert report["would_link"] == 1


def test_dry_run_does_not_hold_a_transaction_across_chunks(session, library, monkeypatch):
    from src.services import reconcile

    for i in range(5):
        _track(session, f"spotify:track:x{i}", title=f"Nope {i}", artist="Band")
    session.commit()
    open_between_chunks: list[bool] = []
    real_chunks = reconcile._unlinked_chunks

    def spy(sess, size):
        for chunk in real_chunks(sess, size):
            yield chunk
            open_between_chunks.append(sess.in_transaction())

    monkeypatch.setattr(reconcile, "_unlinked_chunks", spy)
    reconcile.reconcile_disk(session, str(library["media"]), dry_run=True, chunk_size=2)
    assert open_between_chunks and not any(open_between_chunks)
    assert not session.in_transaction()


def test_apply_rechecks_ownership_before_linking(session, library, monkeypatch):
    """A worker can file a path after the owned-path preload; apply must not
    link that same file to a second track."""
    from src.services import reconcile

    monkeypatch.setattr(reconcile, "_owned_paths", lambda sess, index: set())
    _track(session, "spotify:track:worker", title="Good Song", artist="Band", album="Other",
           duration_ms=180_000, file_path=str(library["good"]), status=TrackStatus.DOWNLOADED.value)
    session.commit()
    report = reconcile.reconcile_disk(session, str(library["media"]), dry_run=False)
    session.expire_all()
    assert session.get(Track, library["good_id"]).file_path is None
    assert report["linked"] == 0


def test_each_file_is_probed_once_across_duplicate_candidates(session, library, monkeypatch):
    """Hundreds of pending tracks share titles with compilation files; each file
    must be read once, not once per candidate (2026-12-04: 132 GB read, 7.5 h)."""
    import mutagen
    from src.services import reconcile

    for i in range(25):
        _track(session, f"spotify:track:stubdupe{i}", title="Stub Song", artist="Band",
               album=f"Comp {i}", duration_ms=180_000)
    session.commit()
    opened: list[str] = []
    real = mutagen.File

    def counting(path, *a, **k):
        opened.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(mutagen, "File", counting)
    reconcile.reconcile_disk(session, str(library["media"]), dry_run=True)
    assert opened.count(str(library["stub"])) == 1
