import json
import os

import pytest

from rsik.local_chroma_slot import restore_slot, sha256_file


def slot_fixture(tmp_path):
    snapshot = tmp_path / "snapshot"
    run = tmp_path / "run"
    run.mkdir()
    source = snapshot / "chroma" / "segment" / "index.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"frozen")
    manifest = {"files": {"chroma/segment/index.bin": {"sha256": sha256_file(source)}}}
    (snapshot / "snapshot-ready.json").write_text(json.dumps(manifest))
    target = run / "chroma" / "PROMPT" / "segment" / "index.bin"
    return snapshot, run, source, target


def test_restore_repairs_changed_bytes_and_reuses_verified_slot(tmp_path):
    snapshot, run, source, target = slot_fixture(tmp_path)
    assert restore_slot(snapshot, run, "PROMPT")["repaired"] == 1
    assert target.read_bytes() == source.read_bytes()
    assert restore_slot(snapshot, run, "PROMPT") == {"checked": 1, "repaired": 0}
    target.write_bytes(b"other!")
    assert restore_slot(snapshot, run, "PROMPT")["repaired"] == 1
    assert target.read_bytes() == b"frozen"


def test_corrupt_source_does_not_replace_last_private_copy(tmp_path):
    snapshot, run, source, target = slot_fixture(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"previous")
    source.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="Frozen Chroma"):
        restore_slot(snapshot, run, "PROMPT")
    assert target.read_bytes() == b"previous"


def test_rejects_alias_to_frozen_file(tmp_path):
    snapshot, run, source, target = slot_fixture(tmp_path)
    target.parent.mkdir(parents=True)
    os.link(source, target)
    with pytest.raises(ValueError, match="shares storage"):
        restore_slot(snapshot, run, "PROMPT")
    with pytest.raises(ValueError, match="slot name"):
        restore_slot(snapshot, run, "../snapshot")
