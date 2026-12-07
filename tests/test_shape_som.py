"""Smoke and contract tests for the shape semantic object model and its CLI."""
from __future__ import annotations

import json
import subprocess
import sys

from graph3d.shape_som import ShapeModel, build_shape_model

SESSIONS = [
    {"id": "s1", "label": "First", "start": "2026-10-01T00:00:00Z", "prompt": "fix the failing test", "tags": ["bug"]},
    {"id": "s2", "label": "Second", "start": "2026-10-02T00:00:00Z", "prompt": "add a new feature", "tags": ["feat"]},
    {"id": "s3", "start": "2026-10-03T00:00:00Z", "prompt": "hello"},
]


def test_build_shape_model_is_valid_and_deterministic():
    first = build_shape_model(SESSIONS, buckets=8)
    second = build_shape_model(SESSIONS, buckets=8)
    assert first == second
    assert [row["id"] for row in first["sessions"]] == ["s1", "s2", "s3"]
    assert first["patterns"]
    assert all(0 <= row["bucket"] < 8 for row in first["sessions"])
    report = ShapeModel().validate(first)
    assert report["ok"], report["errors"]


def test_shape_model_graph_projection_has_nodes():
    shape_model = ShapeModel()
    model = shape_model.build_model(SESSIONS)
    graph = shape_model.to_graph(model)
    assert graph["nodes"]
    json.dumps(graph)


def test_shapes_cli_writes_model_and_graph(tmp_path):
    sessions = tmp_path / "sessions.json"
    sessions.write_text(json.dumps({"sessions": SESSIONS}), encoding="utf-8")
    out = tmp_path / "model.json"
    graph = tmp_path / "graph.json"
    result = subprocess.run(
        [sys.executable, "-m", "graph3d", "shapes", str(sessions), "--out", str(out), "--graph", str(graph)],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["sessions"]
    assert json.loads(graph.read_text(encoding="utf-8"))["nodes"]


def test_shapes_cli_rejects_bad_input(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "graph3d", "shapes", str(bad)], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 1
    assert "error:" in result.stderr