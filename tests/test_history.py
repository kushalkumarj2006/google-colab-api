"""History journal + export converters (phase 2 / T22)."""

import json

import pytest

from colabapi import history


async def test_log_and_get_round_trip(kv):
    await history.log_event(kv, "u1", "sess1", "execution", code="print(1)",
                            outputs=[{"type": "stream", "name": "stdout", "text": "1\n"}],
                            exit_code=0)
    events = await history.get_history(kv, "u1", "sess1")
    assert len(events) == 1
    assert events[0]["event_type"] == "execution"
    assert events[0]["code"] == "print(1)"
    assert events[0]["timestamp"]
    assert await history.get_history(kv, "u1", "nope") == []


async def test_journal_drops_oldest_over_byte_cap(kv, monkeypatch):
    monkeypatch.setattr(history, "MAX_JOURNAL_BYTES", 2000)
    for i in range(50):
        await history.log_event(kv, "u1", "s", "execution", code=f"x{i}",
                                outputs=[{"type": "stream", "name": "stdout", "text": "y" * 100}])
    events = await history.get_history(kv, "u1", "s")
    raw = await kv.get(history.history_key("u1", "s"))
    assert len(raw.encode()) <= 2000
    assert events[-1]["code"] == "x49"
    assert len(events) < 50


async def test_shrink_truncates_huge_output(kv):
    big = "A" * 100_000
    await history.log_event(kv, "u1", "s", "execution", code="plot()",
                            outputs=[{"type": "result", "data": {"image/png": big}}])
    events = await history.get_history(kv, "u1", "s")
    stored = events[0]["outputs"][0]["data"]["image/png"]
    assert len(stored) < 10_000
    assert "truncated" in stored


def test_export_formats():
    events = [
        {"timestamp": "2026-12-16T12:00:00.123456+00:00", "event_type": "session_created",
         "hardware": "t4"},
        {"timestamp": "2026-12-16T12:01:00+00:00", "event_type": "execution", "code": "print(1)",
         "outputs": [{"type": "stream", "name": "stdout", "text": "1\n"},
                     {"type": "error", "ename": "E", "evalue": "v", "traceback": ["tb"]}],
         "exit_code": 0},
    ]
    content, mime, fname = history.export_history(events, "sess1", "jsonl")
    assert mime == "application/x-ndjson" and fname == "sess1.jsonl"
    assert len(content.splitlines()) == 2

    content, mime, fname = history.export_history(events, "sess1", "md")
    assert "# Colab session: sess1" in content and "```python" in content
    assert fname == "sess1.md" and mime == "text/markdown"

    content, mime, fname = history.export_history(events, "sess1", "txt")
    assert "EXECUTION" in content and fname == "sess1.txt"

    content, mime, fname = history.export_history(events, "sess1", "ipynb")
    nb = json.loads(content)
    assert nb["nbformat"] == 4 and nb["cells"][0]["cell_type"] == "markdown"
    code_cell = next(c for c in nb["cells"] if c["cell_type"] == "code")
    assert code_cell["cell_type"] == "code" and code_cell["source"] == "print(1)"
    assert code_cell["outputs"][0]["output_type"] == "stream"
    assert code_cell["outputs"][1]["output_type"] == "error"
    assert fname == "sess1.ipynb" and mime == "application/json"


def test_export_bad_format():
    with pytest.raises(ValueError):
        history.export_history([], "s", "pdf")