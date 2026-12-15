from datetime import datetime, timedelta, timezone

from matter_watchdog.history import HistoryEntry, JsonlHistory

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def test_roundtrip_filters_and_malformed_lines(tmp_path):
    path = tmp_path / "sub" / "h.jsonl"
    h = JsonlHistory(path)
    h.record(HistoryEntry(T0, 21, "Living", "temperature", 21.5))
    h.record(HistoryEntry(T0 + timedelta(hours=1), 21, "Living", "heating_setpoint", 20.0))
    h.record(HistoryEntry(T0 + timedelta(hours=2), 22, "Bed", "temperature", 18.0))
    with path.open("a") as fh:
        fh.write("{broken\n")

    assert len(list(h.read())) == 3
    assert [e.node_id for e in h.read(node_id=22)] == [22]
    assert [e.metric for e in h.read(metric="heating_setpoint")] == ["heating_setpoint"]
    assert len(list(h.read(since=T0 + timedelta(minutes=30)))) == 2


def test_missing_file_reads_empty(tmp_path):
    assert list(JsonlHistory(tmp_path / "nope.jsonl").read()) == []


# ---------------------------------------------------------------- rotation

def entry(i):
    return HistoryEntry(T0 + timedelta(minutes=i), 21, "Living", "temperature", float(i))


def test_rotation_keeps_a_bounded_number_of_files_and_reads_across_them(tmp_path):
    path = tmp_path / "h.jsonl"
    h = JsonlHistory(path, max_bytes=300, backups=2)
    for i in range(60):
        h.record(entry(i))

    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["h.1.jsonl", "h.2.jsonl", "h.jsonl"]                 # never more than `backups` extra files
    values = [e.value for e in h.read()]
    assert values == sorted(values) and values[-1] == 59.0         # chronological across files, newest last
    assert values[0] > 0                                           # the oldest data was dropped
    assert len(values) == len(set(values))                         # nothing duplicated
    assert all(p.stat().st_size < 500 for p in tmp_path.iterdir())


def test_rotation_disabled(tmp_path):
    h = JsonlHistory(tmp_path / "h.jsonl", max_bytes=0, backups=2)
    for i in range(60):
        h.record(entry(i))
    assert [p.name for p in tmp_path.iterdir()] == ["h.jsonl"]
    assert len(list(h.read())) == 60


def test_rotation_without_backups_starts_a_fresh_file(tmp_path):
    h = JsonlHistory(tmp_path / "h.jsonl", max_bytes=300, backups=0)
    for i in range(60):
        h.record(entry(i))
    assert [p.name for p in tmp_path.iterdir()] == ["h.jsonl"]
    assert (tmp_path / "h.jsonl").stat().st_size < 500
    assert list(h.read())[-1].value == 59.0


def test_reader_finds_rotated_files_regardless_of_its_own_settings(tmp_path):
    writer = JsonlHistory(tmp_path / "h.jsonl", max_bytes=300, backups=3)
    for i in range(40):
        writer.record(entry(i))
    reader = JsonlHistory(tmp_path / "h.jsonl")                     # e.g. the CLI, default settings
    assert [e.value for e in reader.read()] == [e.value for e in writer.read()]


# ---------------------------------------------------------------- JSON-lines format

import json  # noqa: E402


def test_file_is_json_lines_one_object_per_line(tmp_path):
    path = tmp_path / "h.jsonl"
    h = JsonlHistory(path)
    h.record(HistoryEntry(T0, 21, "Living", "temperature", 21.5))
    JsonlHistory(path).record(HistoryEntry(T0 + timedelta(minutes=2), 22, "Bed", "system_mode", 4))  # reopened

    lines = path.read_text().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"ts": "2026-12-01T12:00:00+00:00", "node_id": 21, "name": "Living", "metric": "temperature", "value": 21.5},
        {"ts": "2026-12-01T12:02:00+00:00", "node_id": 22, "name": "Bed", "metric": "system_mode", "value": 4},
    ]


def test_awkward_names_survive(tmp_path):
    h = JsonlHistory(tmp_path / "h.jsonl")
    nasty = 'Living room, "south"\nwindow \u00fc\u20ac'
    h.record(HistoryEntry(T0, 21, nasty, "temperature", 20.0))
    assert [e.name for e in h.read()] == [nasty]
    assert len((tmp_path / "h.jsonl").read_text().splitlines()) == 1     # newline was escaped, still one line


def test_values_keep_their_type(tmp_path):
    h = JsonlHistory(tmp_path / "h.jsonl")
    h.record(HistoryEntry(T0, 21, "L", "system_mode", 4))
    h.record(HistoryEntry(T0, 21, "L", "temperature", 21.5))
    values = [e.value for e in h.read()]
    assert values == [4, 21.5] and isinstance(values[0], int) and isinstance(values[1], float)


def test_rotated_files_keep_the_extension_and_every_line_is_valid_json(tmp_path):
    h = JsonlHistory(tmp_path / "h.jsonl", max_bytes=300, backups=2)
    for i in range(60):
        h.record(entry(i))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["h.1.jsonl", "h.2.jsonl", "h.jsonl"]
    for p in tmp_path.iterdir():
        for line in p.read_text().splitlines():
            json.loads(line)


def test_damaged_lines_are_skipped(tmp_path):
    path = tmp_path / "h.jsonl"
    h = JsonlHistory(path)
    h.record(entry(1))
    with path.open("a") as fh:
        fh.write('{"ts": "2026-12-01T12:05:00+00:00", "node_id": "x"}\nnot json at all\n{"half":')
    h.record(entry(2))                      # lands after the unterminated fragment
    values = [e.value for e in h.read()]
    assert values[0] == 1.0 and 1.0 in values
