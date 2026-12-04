"""reconcile_hf reads Hub files as whole-file downloads, never through HfFileSystem. No network: the Hub is a
local folder and the download is a fake that copies from it and records each call."""
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from huggingface_hub.errors import EntryNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import reconcile_hf  # noqa: E402


def state_lines(rows):
    return b"".join(json.dumps(r).encode() + b"\n" for r in rows)


def rows_for(shard, n=2, status=200):
    return [{"shard": shard, "url": f"https://x/{shard}/{i}.pdf", "http_status": status, "sha256": f"h{shard}{i}"}
            for i in range(n)]


class Hub:
    def __init__(self, tmp_path):
        self.root = tmp_path / "hub"
        (self.root / "data").mkdir(parents=True)
        (self.root / "state").mkdir()
        self.downloads = []
        self.listed = None  # override the tree listing

    def add_shard(self, n, rows):
        t = {"url": [r["url"] for r in rows], "http_status": [r["http_status"] for r in rows],
             "sha256": [r["sha256"] for r in rows], "pdf_bytes": [b"%PDF" * 100] * len(rows)}
        pq.write_table(pa.table(t), self.root / "data" / f"files-{n:05d}.parquet")

    @property
    def api(self):
        hub = self

        class Api:
            def list_repo_tree(self, repo_id, repo_type=None, path_in_repo=None):
                names = hub.listed or sorted(p.name for p in (hub.root / "data").iterdir())
                return [SimpleNamespace(path=f"data/{n}") for n in names]

            def file_exists(self, *a, **k):
                raise AssertionError("file_exists sends a request of its own; the state file is downloaded directly")

        return Api()

    def download(self, path, local_dir):
        self.downloads.append(path)
        src = self.root / path
        if not src.exists():
            raise EntryNotFoundError.__new__(EntryNotFoundError)
        dest = Path(local_dir) / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dest)
        return str(dest)


@pytest.fixture
def world(tmp_path):
    hub = Hub(tmp_path)
    rows = {n: rows_for(n) for n in range(4)}
    for n, r in rows.items():
        hub.add_shard(n, r)
    raw = state_lines([d for r in rows.values() for d in r])
    (hub.root / "state" / "uploaded.jsonl").write_bytes(raw)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "uploaded.jsonl").write_bytes(raw)
    return hub, rows, state_dir


def run(hub, state_dir, **kw):
    return reconcile_hf.reconcile(str(state_dir), "x/y", api=hub.api, download=hub.download, **kw)


def test_matching_hub_and_state_pass_with_one_download_per_checked_shard_plus_the_state_file(world):
    hub, _, state_dir = world
    failures, notes = run(hub, state_dir, shards="2")
    assert failures == []
    assert hub.downloads == ["data/files-00002.parquet", "data/files-00003.parquet", "state/uploaded.jsonl"]
    assert any("matches local" in n for n in notes)


def test_a_row_that_differs_in_a_checked_shard_is_reported(world):
    hub, rows, state_dir = world
    bad = [dict(r) for r in rows[3]]
    bad[1]["sha256"] = "tampered"
    hub.add_shard(3, bad)
    failures, _ = run(hub, state_dir, shards="2")
    assert any(f.startswith("shard 3:") and "1 rows differ" in f for f in failures)


def test_shard_sets_and_state_file_differences_are_reported(world):
    hub, rows, state_dir = world
    hub.add_shard(4, rows_for(4))  # on the Hub, not in state
    (hub.root / "state" / "uploaded.jsonl").write_bytes(b"{}\n")
    failures, _ = run(hub, state_dir, shards="2")
    assert any("on Hub but not in state: [4]" in f for f in failures)
    assert any("differs from local" in f for f in failures)


def test_state_file_not_on_the_hub_is_a_note_not_a_failure(world):
    hub, _, state_dir = world
    (hub.root / "state" / "uploaded.jsonl").unlink()
    failures, notes = run(hub, state_dir, shards="1")
    assert failures == [] and any("not on the Hub yet" in n for n in notes)


def test_explicit_shard_list_and_all(world):
    hub, _, state_dir = world
    assert run(hub, state_dir, shards="0,3")[0] == []
    assert hub.downloads[:2] == ["data/files-00000.parquet", "data/files-00003.parquet"]
    hub.downloads.clear()
    assert run(hub, state_dir, shards="all")[0] == []
    assert len(hub.downloads) == 5  # four shards and the state file


def test_a_shard_listed_on_the_hub_but_not_downloadable_raises(world):
    hub, _, state_dir = world
    (hub.root / "data" / "files-00003.parquet").unlink()
    hub.listed = [f"files-{n:05d}.parquet" for n in range(4)]
    with pytest.raises(EntryNotFoundError):
        run(hub, state_dir, shards="2")


def test_downloaded_copies_are_deleted_after_reading(world, monkeypatch):
    hub, _, state_dir = world
    made = []
    orig = reconcile_hf.tempfile.mkdtemp
    monkeypatch.setattr(reconcile_hf.tempfile, "mkdtemp", lambda **k: made.append(orig(**k)) or made[-1])
    run(hub, state_dir, shards="2")
    assert made and not any(Path(d).exists() for d in made)


def test_module_does_not_use_hffilesystem():
    src = Path(reconcile_hf.__file__).read_text()
    assert "HfFileSystem()" not in src and "fs.open" not in src
