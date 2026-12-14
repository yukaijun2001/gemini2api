from app.core.response_history import ResponseHistory


def test_empty_or_unbounded_keys_are_rejected():
    history = ResponseHistory()
    for scope, response_id in [("", "id"), ("a", ""), ("a", "i" * 257), ("a" * 257, "id")]:
        assert not history.save(scope, response_id, [{}])
        assert history.get(scope, response_id) is None


def test_same_id_is_isolated_by_scope_and_clear_removes_all_scopes():
    history = ResponseHistory()
    assert history.save("a", "resp_1", [{"content": "first"}])
    assert history.get("b", "resp_1") is None
    assert history.save("b", "resp_1", [{"content": "second"}])
    assert history.get("a", "resp_1") == [{"content": "first"}]
    assert history.get("b", "resp_1") == [{"content": "second"}]
    history.clear()
    assert history.get("a", "resp_1") is None
    assert history.get("b", "resp_1") is None


def test_saved_and_returned_snapshots_are_independent():
    history = ResponseHistory()
    items = [
        {"role": "user", "content": [{"type": "input_text", "text": "天气"}]},
        {"type": "function_call", "call_id": "call_1", "name": "weather", "arguments": "{}"},
    ]
    assert history.save("a", "resp_1", items)
    items[0]["content"][0]["text"] = "changed"
    branch = history.get("a", "resp_1")
    assert branch[0]["content"][0]["text"] == "天气"
    branch[1]["name"] = "changed"
    branch.append({"type": "function_call_output", "call_id": "call_1", "output": "晴"})
    reread = history.get("a", "resp_1")
    assert len(reread) == 2
    assert reread[1] == items[1]


def test_expiry_is_relative_to_each_save_not_last_read():
    now = 0
    history = ResponseHistory(ttl_seconds=10, clock=lambda: now)
    assert history.save("a", "first", [{}])
    now = 9
    assert history.save("a", "second", [{}])
    assert history.get("a", "first") == [{}]
    now = 10
    assert history.get("a", "first") is None
    assert history.get("a", "second") == [{}]
    now = 19
    assert history.get("a", "second") is None


def test_entry_limit_evicts_oldest_write_across_scopes():
    history = ResponseHistory(max_entries=2)
    assert history.save("a", "first", [{}])
    assert history.save("b", "second", [{}])
    assert history.save("a", "first", [{"new": True}])
    assert history.save("c", "third", [{}])
    assert history.get("a", "first") == [{"new": True}]
    assert history.get("b", "second") is None
    assert history.get("c", "third") == [{}]


def test_total_byte_budget_counts_replacements_and_clear():
    history = ResponseHistory(max_total_bytes=8)  # Exactly two `[{}]` snapshots.
    assert history.save("a", "first", [{}])
    assert history.save("b", "second", [{}])
    assert history.save("b", "second", [{}])
    assert history.get("a", "first") == [{}]
    assert not history.save("a", "oversized", [{"content": "text"}])
    assert history.get("a", "first") == [{}]
    assert history.save("b", "third", [{}])
    assert history.get("a", "first") is None
    assert history.get("b", "second") == [{}]
    assert history.get("b", "third") == [{}]
    history.clear()
    assert history.save("a", "fourth", [{}])


def test_rejects_over_budget_snapshots_without_truncating_or_replacing():
    history = ResponseHistory(max_items=1, max_response_bytes=11)
    assert history.save("a", "id", [{"v": "x"}])  # 11 bytes
    assert not history.save("a", "id", [{"v": "猫"}])  # 13 bytes, 11 characters
    assert not history.save("a", "id", [{}, {}])
    assert history.get("a", "id") == [{"v": "x"}]


def test_invalid_snapshots_are_silent_misses(caplog):
    history = ResponseHistory()
    assert not history.save("a", "id", [{"private": object()}])
    assert not history.save("a", "id", [{"private": float("nan")}])
    assert not history.save("a", "id", [{"private": "\ud800"}])
    assert history.get("a", "id") is None
    assert not caplog.records


def test_worker_binding_is_scoped_and_never_part_of_items_or_logs(caplog):
    history = ResponseHistory()
    items = [{"content": "first"}]
    assert history.save("a", "resp_1", items, worker_account_id="slot-a")
    assert history.worker_account("b", "resp_1") is None
    assert history.save("b", "resp_1", [{}], worker_account_id="slot-b")
    assert history.worker_account("a", "resp_1") == "slot-a"
    assert history.worker_account("b", "resp_1") == "slot-b"
    assert history.get("a", "resp_1") == items == [{"content": "first"}]
    assert history.get("b", "resp_1") == [{}]
    history.discard("a", "resp_1")
    assert history.worker_account("a", "resp_1") is None
    assert history.worker_account("b", "resp_1") == "slot-b"
    history.clear()
    assert history.worker_account("b", "resp_1") is None
    assert not caplog.records


def test_worker_binding_expires_and_is_evicted_alongside_snapshot():
    now = 0
    history = ResponseHistory(ttl_seconds=10, max_entries=1, clock=lambda: now)
    assert history.save("a", "first", [{}], worker_account_id="slot-a")
    assert history.save("b", "second", [{}], worker_account_id="slot-b")
    assert history.worker_account("a", "first") is None
    now = 9
    assert history.worker_account("b", "second") == "slot-b"
    now = 10
    assert history.worker_account("b", "second") is None
    assert history.get("b", "second") is None


def test_snapshot_replacement_changes_or_clears_worker_binding_atomically():
    history = ResponseHistory(max_items=1)
    assert history.save("a", "id", [{}], worker_account_id="first")
    assert not history.save("a", "id", [{}, {}], worker_account_id="ignored")
    assert not history.save("a", "id", [{}], worker_account_id="x" * 257)
    assert history.worker_account("a", "id") == "first"
    assert history.save("a", "id", [{"v": 2}], worker_account_id="second")
    assert history.worker_account("a", "id") == "second"
    assert history.save("a", "id", [{"v": 3}])
    assert history.worker_account("a", "id") is None
    assert history.get("a", "id") == [{"v": 3}]
