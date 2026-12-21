"""Exact native transcript checkpoints for the opt-in managed OMP sleep/wake path."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from provider_backends.omp import checkpoint as checkpoint_module
from provider_backends.omp.checkpoint import checkpoint

SID = "019fdd2b-8362-7958-9e85-d0a5eed17084"
OTHER = "019fdc51-3c3a-7c21-9c0e-6a3f4b2d0003"
CANARY = "CCB_OMP_CHECKPOINT_CANARY_5B1D"
STAMP = "2026-12-15T10:00:00.000Z"
# What a parent compares across sleep and wake; ``leaf_id`` is deliberately not one of them.
STABLE = ("session_path", "session_id", "history_leaf_id", "fingerprint")


def _line(record: dict) -> str:
    return json.dumps(record) + "\n"


def _title_slot(title: str = "Draft title", source: str | None = "auto", updated: str = STAMP) -> str:
    # OMP's fixed-width first line: its serializer pads it to exactly 256 bytes.
    slot: dict = {"type": "title", "v": 1, "title": title, "updatedAt": updated, "pad": ""}
    if source is not None:
        slot["source"] = source
    slot["pad"] = " " * (256 - len(_line(slot).encode()))
    return _line(slot)


SLOT = _title_slot()


def _header(cwd: Path, **extra: object) -> dict:
    return {
        "type": "session", "version": 3, "id": SID, "title": "Draft title", "titleSource": "auto",
        "timestamp": STAMP, "cwd": str(cwd), **extra,
    }


def _message(entry_id: str, parent: str | None, role: str, text: str) -> dict:
    return {
        "type": "message", "id": entry_id, "parentId": parent, "timestamp": STAMP,
        "message": {"role": role, "content": [{"type": "text", "text": text}]},
    }


def _usage(entry_id: str, parent: str | None, purpose: str, **extra: object) -> dict:
    return {"type": "model_usage", "id": entry_id, "parentId": parent, "timestamp": STAMP, "purpose": purpose, **extra}


def _marker(entry_id: str, parent: str | None, custom_type: str) -> dict:
    record: dict = {
        "type": "custom", "id": entry_id, "parentId": parent, "timestamp": STAMP, "customType": custom_type,
    }
    if custom_type == "session_exit":
        record["data"] = {"reason": "dispose", "kind": "normal", "recordedAt": STAMP}
    return record


@pytest.fixture
def native(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    root = tmp_path / "managed sessions"
    root.mkdir()
    return SimpleNamespace(work=work, root=root, path=root / f"2026-12-15T10-00-00-000Z_{SID}.jsonl")


def _conversation(fx) -> tuple[dict, ...]:
    return (
        _header(fx.work),
        _message("aaa00001", None, "user", CANARY),
        _message("aaa00002", "aaa00001", "assistant", f"reply {CANARY}"),
    )


def _write(path: Path, *records: dict, title: str | None = SLOT) -> None:
    path.write_text((title or "") + "".join(_line(record) for record in records), encoding="utf-8")


def _append(path: Path, *records: dict) -> None:
    _append_raw(path, "".join(_line(record) for record in records).encode())


def _append_raw(path: Path, data: bytes) -> None:
    with path.open("ab") as stream:
        stream.write(data)


def _probe(path: Path, leaf: str, session_id: str = SID) -> dict:
    return {
        "session_id": session_id, "leaf_id": leaf, "session_path": str(path),
        "runtime_instance_id": "instance-1", "pid": 4242, "state": "idle", "activity_epoch": 3,
    }


def _resolve(fx, leaf: str) -> dict:
    return checkpoint(_probe(fx.path, leaf), work_dir=fx.work, session_dir=fx.root)


def test_checkpoint_returns_the_transcript_identity_without_its_body(native):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)
    result = _resolve(native, "aaa00002")
    assert result == {
        "schema_version": 1, "session_path": str(native.path), "session_id": SID,
        "leaf_id": "aaa00002", "history_leaf_id": "aaa00002", "fingerprint": result["fingerprint"],
    }
    assert json.loads(json.dumps(result)) == result
    rendered = json.dumps(result)
    assert CANARY not in rendered and "message" not in rendered
    assert len(result["fingerprint"]) == 64


def test_identity_stays_equal_across_native_exit_resume_and_title_rewrite(native):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)
    before = _resolve(native, "aaa00002")
    # ctx.shutdown(): OMP appends its own exit marker behind the probed leaf and flushes.
    exited = _marker("aaa00003", "aaa00002", "session_exit")
    _append(native.path, exited)
    # Only a marker landed, so the pre-exit probe still describes the same history.
    assert _resolve(native, "aaa00002") == before
    # The next launch reloads the same file: a rename or full rewrite refreshes the
    # slot and the header titles folded from it, then startup appends its marker.
    _write(
        native.path, dict(header, title="Renamed", titleSource="user"), *entries, exited,
        title=_title_slot("Renamed", "user", "2026-12-16T08:00:00.000Z"),
    )
    _append(native.path, _marker("aaa00004", "aaa00003", "session_activation"))
    after = _resolve(native, "aaa00004")
    assert after["leaf_id"] == "aaa00004"
    assert {key: after[key] for key in STABLE} == {key: before[key] for key in STABLE}


@pytest.mark.parametrize("damage", ["appended_turn", "edited_entry", "other_branch", "other_file"])
def test_any_history_change_breaks_equality(native, damage):
    header, first, second = _conversation(native)
    _write(native.path, header, first, second)
    before = _resolve(native, "aaa00002")
    if damage == "appended_turn":
        _append(
            native.path, _marker("aaa00003", "aaa00002", "session_exit"),
            _marker("aaa00004", "aaa00003", "session_activation"),
            _message("aaa00005", "aaa00004", "user", "one more turn"),
        )
        after = _resolve(native, "aaa00005")
    elif damage == "edited_entry":
        _write(native.path, header, first, dict(second, message={"role": "assistant", "content": []}))
        after = _resolve(native, "aaa00002")
    elif damage == "other_branch":
        # A rewind kept the probed answer but moved the active leaf onto a sibling.
        _append(native.path, _message("aaa00003", "aaa00001", "assistant", "branch answer"))
        after = _resolve(native, "aaa00003")
    else:
        # The same conversation under another session id is another transcript.
        twin = native.root / f"2026-12-15T11-00-00-000Z_{OTHER}.jsonl"
        _write(twin, _header(native.work, id=OTHER), first, second)
        after = checkpoint(_probe(twin, "aaa00002", OTHER), work_dir=native.work, session_dir=native.root)
    assert after["fingerprint"] != before["fingerprint"]


def test_probed_leaf_follows_native_replay_rules(native):
    header, first, second = _conversation(native)
    # Late usage is written off the active branch and replays to the leaf it captured.
    _write(native.path, header, first, second, _usage("aaa00003", "aaa00001", "title", activeLeafId="aaa00002"))
    assert _resolve(native, "aaa00002")["history_leaf_id"] == "aaa00002"
    with pytest.raises(ValueError, match="omp_checkpoint_leaf_mismatch"):
        _resolve(native, "aaa00003")  # the last record is not the leaf
    # Usage recorded on the branch while idle (a cache warm) does move the leaf.
    _append(native.path, _usage("aaa00004", "aaa00002", "cache-warm"))
    assert _resolve(native, "aaa00004")["leaf_id"] == "aaa00004"
    with pytest.raises(ValueError, match="omp_checkpoint_leaf_mismatch"):
        _resolve(native, "aaa00002")  # a probe taken before that write is stale
    # A cleared leaf leaves nothing an exact resume continues from.
    _append(native.path, _usage("aaa00005", "aaa00004", "title", activeLeafId=None))
    with pytest.raises(ValueError, match="omp_checkpoint_leaf_mismatch"):
        _resolve(native, "aaa00005")


@pytest.mark.parametrize("damage", [
    "not_dict", "missing_session_id", "leaf_none", "empty_leaf", "padded_leaf", "blank_session_path",
    "relative_path", "dotdot_path", "unnormalized_path", "tilde_path", "nul",
])
def test_probe_must_be_nonempty_absolute_and_normalized(native, damage):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)
    probe = _probe(native.path, "aaa00002")
    if damage == "not_dict":
        probe = json.dumps(probe)
    elif damage == "missing_session_id":
        probe.pop("session_id")
    elif damage == "leaf_none":
        probe["leaf_id"] = None
    elif damage == "empty_leaf":
        probe["leaf_id"] = ""
    elif damage == "padded_leaf":
        probe["leaf_id"] = " aaa00002 "
    elif damage == "blank_session_path":
        probe["session_path"] = " "
    elif damage == "relative_path":
        probe["session_path"] = native.path.name
    elif damage == "dotdot_path":
        probe["session_path"] = str(native.root / ".." / native.root.name / native.path.name)
    elif damage == "unnormalized_path":
        probe["session_path"] = f"{native.root}//{native.path.name}"
    elif damage == "tilde_path":
        probe["session_path"] = f"~/{native.path.name}"
    else:
        probe["session_path"] = f"{native.path}\x00"
    with pytest.raises(ValueError, match="omp_checkpoint_probe_invalid"):
        checkpoint(probe, work_dir=native.work, session_dir=native.root)


@pytest.mark.parametrize("damage,reason", [
    ("missing", "native_session_missing"),
    ("outside", "native_session_path_mismatch"),
    ("nested", "native_session_path_mismatch"),
    ("foreign_name", "native_session_path_mismatch"),
    ("symlinked_file", "native_session_path_symlinked"),
    ("symlinked_dir", "native_session_path_symlinked"),
])
def test_untrusted_transcript_paths_are_rejected(native, damage, reason):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)
    path, session_dir = native.path, native.root
    if damage == "missing":
        native.path.unlink()
    elif damage == "outside":
        path = native.path.parent.parent / native.path.name
        native.path.rename(path)
    elif damage == "nested":
        (native.root / "bucket").mkdir()
        path = native.root / "bucket" / native.path.name
        native.path.rename(path)
    elif damage == "foreign_name":
        path = native.root / f"2026-12-15T10-00-00-000Z_{OTHER}.jsonl"
        native.path.rename(path)
    elif damage == "symlinked_file":
        real = native.path.parent.parent / "real.jsonl"
        native.path.rename(real)
        native.path.symlink_to(real)
    else:
        real_root = native.root.parent / "elsewhere"
        native.root.rename(real_root)
        native.root.symlink_to(real_root, target_is_directory=True)
    with pytest.raises(ValueError, match=f"omp_checkpoint_{reason}"):
        checkpoint(_probe(path, "aaa00002"), work_dir=native.work, session_dir=session_dir)


@pytest.mark.parametrize("damage,reason", [
    ("probe_id", "native_session_path_mismatch"),
    ("id", "native_session_header_mismatch"),
    ("cwd", "native_work_dir_mismatch"),
    ("relative_cwd", "native_work_dir_mismatch"),
    ("version", "header_version_unsupported"),
    ("legacy_version", "header_version_unsupported"),
    ("parentSession", "session_lineage"),
    ("branchOf", "session_lineage"),
    ("continuationOf", "session_lineage"),
    ("previousSessionFiles", "session_lineage"),
    ("forkTrigger", "session_lineage"),
])
def test_header_must_be_current_self_contained_and_bound_to_the_work_dir(native, damage, reason):
    header, *entries = _conversation(native)
    session_id = SID
    if damage == "probe_id":
        session_id = OTHER
    elif damage == "id":
        header["id"] = OTHER
    elif damage == "cwd":
        header["cwd"] = str(native.root)
    elif damage == "relative_cwd":
        header["cwd"] = "work"
    elif damage == "version":
        header["version"] = 2
    elif damage == "legacy_version":
        header.pop("version")
    elif damage == "previousSessionFiles":
        header[damage] = [str(native.root / f"2026-12-01T00-00-00-000Z_{SID}.jsonl")]
    else:
        header[damage] = OTHER
    _write(native.path, header, *entries)
    with pytest.raises(ValueError, match=f"omp_checkpoint_{reason}"):
        checkpoint(_probe(native.path, "aaa00002", session_id), work_dir=native.work, session_dir=native.root)


@pytest.mark.parametrize("damage,reason", [
    ("version", "native_session_header_mismatch"),
    ("bool_version", "native_session_header_mismatch"),
    ("source", "native_session_header_mismatch"),
    ("missing_pad", "native_session_header_mismatch"),
    ("short_slot", "title_slot_invalid"),
    ("second_slot", "native_session_header_mismatch"),
])
def test_title_slot_must_be_the_typed_fixed_width_first_line(native, damage, reason):
    header, *entries = _conversation(native)
    slot = json.loads(SLOT)
    if damage == "version":
        slot["v"] = 2
    elif damage == "bool_version":
        slot["v"] = True
    elif damage == "source":
        slot["source"] = "agent"
    elif damage == "missing_pad":
        slot.pop("pad")
    elif damage == "short_slot":
        slot["pad"] = ""
    title = _line(slot)
    if damage == "second_slot":
        title = SLOT + SLOT
    _write(native.path, header, *entries, title=title)
    with pytest.raises(ValueError, match=f"omp_checkpoint_{reason}"):
        _resolve(native, "aaa00002")


@pytest.mark.parametrize("damage", ["not_json", "blank", "array", "truncated_tail", "bom", "nan", "bad_utf8"])
def test_malformed_records_are_rejected(native, damage):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)
    if damage == "not_json":
        _append_raw(native.path, b"{not json\n")
    elif damage == "blank":
        _append_raw(native.path, b"\n")
    elif damage == "array":
        _append_raw(native.path, b"[]\n")
    elif damage == "truncated_tail":
        native.path.write_bytes(native.path.read_bytes()[:-8])  # torn final record
    elif damage == "bom":
        native.path.write_bytes(b"\xef\xbb\xbf" + native.path.read_bytes())
    elif damage == "nan":
        _append_raw(
            native.path,
            b'{"type":"model_usage","id":"aaa00003","parentId":"aaa00002","timestamp":"' + STAMP.encode()
            + b'","usage":NaN}\n',
        )
    else:
        _append_raw(native.path, b"\xff\xfe\n")
    # Text header validation can decode ahead into the malformed tail.
    reason = 'record_malformed|native_session_header_invalid' if damage == 'bad_utf8' else 'record_malformed'
    with pytest.raises(ValueError, match=f'omp_checkpoint_({reason})$'):
        _resolve(native, "aaa00002")


@pytest.mark.parametrize("damage", [
    "duplicate_id", "dangling_parent", "child_before_parent", "dangling_active_leaf", "misplaced_header",
])
def test_entry_tree_must_be_closed_and_in_file_order(native, damage):
    header, first, second = _conversation(native)
    third = _message("aaa00003", "aaa00002", "user", "next turn")
    if damage == "duplicate_id":
        records = (header, first, second, dict(third, id="aaa00002"))
    elif damage == "dangling_parent":
        records = (header, first, second, dict(third, parentId="ffffff99"))
    elif damage == "child_before_parent":
        records = (header, first, third, second)
    elif damage == "dangling_active_leaf":
        records = (header, first, second, _usage("aaa00003", "aaa00001", "title", activeLeafId="ffffff99"))
    else:
        records = (header, first, dict(header), second)
    _write(native.path, *records)
    with pytest.raises(ValueError, match="omp_checkpoint_entry_tree_invalid"):
        _resolve(native, "aaa00003")


def test_transcripts_without_history_have_no_checkpoint(native):
    _write(native.path, _header(native.work))
    with pytest.raises(ValueError, match="omp_checkpoint_transcript_empty"):
        _resolve(native, "aaa00002")
    _append(native.path, _marker("aaa00003", None, "session_activation"))
    with pytest.raises(ValueError, match="omp_checkpoint_transcript_empty"):
        _resolve(native, "aaa00003")


def test_lifecycle_markers_are_not_history_wherever_they_sit(native):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)
    history_only = _resolve(native, "aaa00002")
    _append(
        native.path, _marker("aaa00003", "aaa00002", "session_exit"),
        _marker("aaa00004", "aaa00003", "session_activation"),
    )
    assert _resolve(native, "aaa00004")["fingerprint"] == history_only["fingerprint"]
    # A turn recorded after the wake is history even when it hangs off a marker.
    _append(native.path, _message("aaa00005", "aaa00004", "user", "after wake"))
    assert _resolve(native, "aaa00005")["fingerprint"] != history_only["fingerprint"]
    with pytest.raises(ValueError, match="omp_checkpoint_leaf_mismatch"):
        _resolve(native, "aaa00004")  # a probe left on the marker is now stale


def test_fingerprint_digests_canonical_records_not_line_bytes(native):
    header, first, second = _conversation(native)
    _write(native.path, header, first, second)
    reference = _resolve(native, "aaa00002")
    reordered = json.dumps({key: second[key] for key in reversed(list(second))}, separators=(", ", " : ")) + "\n"
    native.path.write_text(SLOT + _line(header) + _line(first) + reordered, encoding="utf-8")
    assert _resolve(native, "aaa00002") == reference


def test_unreadable_transcript_surfaces_as_os_error(native, monkeypatch):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)

    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "blocked")

    monkeypatch.setattr(
        checkpoint_module, "os",
        SimpleNamespace(open=refuse, O_RDONLY=os.O_RDONLY, fdopen=os.fdopen, close=os.close),
    )
    with pytest.raises(OSError, match="blocked"):
        _resolve(native, "aaa00002")


@pytest.mark.parametrize("title", [None, _title_slot(source=None)], ids=["no_slot", "slot_without_source"])
def test_title_metadata_never_reaches_the_fingerprint(native, title):
    header, *entries = _conversation(native)
    _write(native.path, header, *entries)
    reference = _resolve(native, "aaa00002")["fingerprint"]
    _write(native.path, header, *entries, title=title)
    assert _resolve(native, "aaa00002")["fingerprint"] == reference
