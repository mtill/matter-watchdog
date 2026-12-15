from matter_watchdog.state_store import SetpointMemory


def test_persists_across_instances(tmp_path):
    path = tmp_path / "s" / "state.json"
    m = SetpointMemory(path)
    m.set(21, 21.5)
    m.set(22, 19.0)
    m.clear(22)
    assert SetpointMemory(path).get(21) == 21.5
    assert SetpointMemory(path).get(22) is None


def test_tolerates_missing_and_corrupt_files(tmp_path):
    assert SetpointMemory(tmp_path / "nope.json").get(1) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert SetpointMemory(bad).get(1) is None
    odd = tmp_path / "odd.json"
    odd.write_text('{"previous_setpoints": {"21": "warm", "x": 1}}')
    assert SetpointMemory(odd).get(21) is None


def test_memory_only_mode():
    m = SetpointMemory()
    m.set(1, 20.0)
    assert m.get(1) == 20.0
