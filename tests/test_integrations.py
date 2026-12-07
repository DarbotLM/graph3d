"""Consolidated integration tests for graph3d legacy test modules."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import networkx as nx
import pytest
from networkx.readwrite import json_graph

import graph3d.google_workspace as gw
from graph3d.__main__ import _CLAUDE_MD_MARKER, claude_install, claude_uninstall
from graph3d.analyze import god_nodes, suggest_questions, surprising_connections
from graph3d.benchmark import (
    _hr,
    _query_subgraph_tokens,
    _safe,
    print_benchmark,
    run_benchmark,
)
from graph3d.build import build_from_json, find_dangling_edges
from graph3d.cluster import cluster, score_all
from graph3d.detect import detect
from graph3d.export import to_html, to_json, to_obsidian
from graph3d.extract import extract
from graph3d.ingest import save_query_result
from graph3d.prs import (
    PRInfo,
    _classify,
    _detect_default_branch,
    _parse_ci,
    _path_match,
    build_community_labels,
    compute_pr_impact,
    fetch_worktrees,
    format_prs_text,
)
from graph3d.report import generate
from graph3d.snapshot import (
    PublishResult,
    SnapshotConcurrencyError,
    publish_bundle,
    read_current_generation,
    read_generation_manifest,
)
from graph3d.transcribe import (
    VIDEO_EXTENSIONS,
    build_whisper_prompt,
    transcribe,
    transcribe_all,
)
from graph3d.wiki import to_wiki


FIXTURES = Path(__file__).parent / "fixtures"


def _failures_assert(failures: list[str]) -> None:
    assert not failures, "\n".join(failures)


def _make_pr(
    number: int = 1,
    title: str = "Test PR",
    branch: str = "feature",
    base_branch: str = "v8",
    author: str = "alice",
    is_draft: bool = False,
    review_decision: str = "",
    ci_status: str = "SUCCESS",
    updated_at: datetime | None = None,
    expected_base: str = "v8",
) -> PRInfo:
    if updated_at is None:
        updated_at = datetime.now(timezone.utc) - timedelta(days=1)
    return PRInfo(
        number=number,
        title=title,
        branch=branch,
        base_branch=base_branch,
        author=author,
        is_draft=is_draft,
        review_decision=review_decision,
        ci_status=ci_status,
        updated_at=updated_at,
        expected_base=expected_base,
    )


def _prs_graph() -> nx.Graph:
    graph = nx.Graph()
    graph.add_node("n1", source_file="src/auth/api.py", community=0)
    graph.add_node("n2", source_file="src/auth/api.py", community=0)
    graph.add_node("n3", source_file="src/utils/helpers.py", community=1)
    return graph


def _wiki_graph() -> nx.Graph:
    graph = nx.Graph()
    graph.add_node("n1", label="parse", file_type="code", source_file="parser.py", community=0)
    graph.add_node("n2", label="validate", file_type="code", source_file="parser.py", community=0)
    graph.add_node("n3", label="render", file_type="code", source_file="renderer.py", community=1)
    graph.add_node("n4", label="stream", file_type="code", source_file="renderer.py", community=1)
    graph.add_edge("n1", "n2", relation="calls", confidence="EXTRACTED", weight=1.0)
    graph.add_edge("n1", "n3", relation="references", confidence="INFERRED", weight=1.0)
    graph.add_edge("n3", "n4", relation="calls", confidence="EXTRACTED", weight=1.0)
    return graph


def _benchmark_graph() -> nx.Graph:
    graph = nx.Graph()
    graph.add_node("n1", label="authentication", source_file="auth.py", source_location="L1", community=0)
    graph.add_node("n2", label="api_handler", source_file="api.py", source_location="L5", community=0)
    graph.add_node("n3", label="main_entry", source_file="main.py", source_location="L1", community=1)
    graph.add_node("n4", label="error_handler", source_file="errors.py", source_location="L1", community=1)
    graph.add_node("n5", label="database_layer", source_file="db.py", source_location="L1", community=2)
    graph.add_edge("n1", "n2", relation="calls", confidence="INFERRED")
    graph.add_edge("n2", "n3", relation="imports", confidence="EXTRACTED")
    graph.add_edge("n3", "n4", relation="uses", confidence="EXTRACTED")
    graph.add_edge("n5", "n2", relation="provides", confidence="EXTRACTED")
    return graph


def _write_graph(graph: nx.Graph, path: Path) -> None:
    path.write_text(json.dumps(json_graph.node_link_data(graph, edges="links")))


def test_pipeline_end_to_end(tmp_path):
    failures = []
    detection = detect(FIXTURES)
    if detection["total_files"] <= 0:
        failures.append("detect should find fixture files")
    if "files" not in detection:
        failures.append("detect result should include files")
    code_files = [Path(file) for file in detection["files"].get("code", [])]
    if not code_files:
        failures.append("fixtures should include code files")
    if not detection["files"].get("document", []):
        failures.append("fixtures should include document files")

    extraction = extract(code_files)
    graph = build_from_json(extraction)
    communities = cluster(graph)
    cohesion = score_all(graph, communities)
    gods = god_nodes(graph)
    surprises = surprising_connections(graph, communities)
    labels = {community_id: f"Group {community_id}" for community_id in communities}
    questions = suggest_questions(graph, communities, labels)
    report = generate(
        graph,
        communities,
        cohesion,
        labels,
        gods,
        surprises,
        detection,
        {"input": 0, "output": 0},
        str(FIXTURES),
        suggested_questions=questions,
    )

    checks = [
        ("extraction nodes", len(extraction["nodes"]) > 0),
        ("extraction edges", len(extraction["edges"]) > 0),
        ("graph nodes", graph.number_of_nodes() > 0),
        ("graph edges", graph.number_of_edges() > 0),
        ("communities", len(communities) > 0),
        ("cohesion length", len(cohesion) == len(communities)),
        ("god nodes", len(gods) > 0),
        ("god node shape", all("id" in node and "degree" in node for node in gods)),
        ("surprises list", isinstance(surprises, list)),
        ("questions list", isinstance(questions, list)),
        ("report god nodes", "God Nodes" in report),
        ("report communities", "Communities" in report),
        ("report length", len(report) > 100),
        ("top god in report", gods and gods[0]["label"] in report),
    ]
    failures.extend(name for name, passed in checks if not passed)
    for community_id, score in cohesion.items():
        if not 0.0 <= score <= 1.0:
            failures.append(f"cohesion {community_id} out of range: {score}")
    all_community_nodes = {node for nodes in communities.values() for node in nodes}
    for node in graph.nodes():
        if node not in all_community_nodes:
            failures.append(f"node {node!r} missing community")
    valid_confidence = {"EXTRACTED", "INFERRED", "AMBIGUOUS"}
    for edge in extraction["edges"]:
        if edge["confidence"] not in valid_confidence:
            failures.append(f"invalid edge confidence: {edge['confidence']}")
    for source, target in graph.edges():
        if source == target:
            failures.append(f"self-loop found on node {source!r}")

    json_path = tmp_path / "graph.json"
    to_json(graph, communities, str(json_path))
    data = json.loads(json_path.read_text())
    if "nodes" not in data or "links" not in data:
        failures.append("exported graph should use nodes and links")
    if not all("community" in node for node in data.get("nodes", [])):
        failures.append("exported nodes should include community")

    html_path = tmp_path / "graph.html"
    to_html(graph, communities, str(html_path), community_labels=labels)
    html = html_path.read_text()
    if "vis-network" not in html or "RAW_NODES" not in html:
        failures.append("HTML export should include vis-network and RAW_NODES")

    vault_path = tmp_path / "obsidian"
    note_count = to_obsidian(graph, communities, str(vault_path), community_labels=labels, cohesion=cohesion)
    if note_count <= 0:
        failures.append("obsidian export should write notes")
    if not (vault_path / ".obsidian" / "graph.json").exists():
        failures.append("obsidian export should write .obsidian graph config")
    if not list(vault_path.glob("*.md")):
        failures.append("obsidian export should write markdown files")
    # Karpathy LLM Wiki vault scaffolding
    for rel in (
        "index.md",
        "log.md",
        "AGENTS.md",
        "assets/.gitkeep",
        ".obsidian/app.json",
        ".obsidian/core-plugins.json",
        ".obsidian/community-plugins.json",
        ".obsidian/hotkeys.json",
    ):
        if not (vault_path / rel).exists():
            failures.append(f"obsidian export should write {rel}")
    app_cfg = (vault_path / ".obsidian" / "app.json").read_text(encoding="utf-8")
    if "attachmentFolderPath" not in app_cfg or "assets" not in app_cfg:
        failures.append("obsidian app.json should set attachment folder to assets")
    agents = (vault_path / "AGENTS.md").read_text(encoding="utf-8")
    for required in ("Ingest", "Query", "Lint", "index.md", "log.md"):
        if required not in agents:
            failures.append(f"obsidian AGENTS.md schema missing {required}")
    log_text = (vault_path / "log.md").read_text(encoding="utf-8")
    if "## [" not in log_text or "export" not in log_text:
        failures.append("obsidian log.md should have parseable export entry")
    index_text = (vault_path / "index.md").read_text(encoding="utf-8")
    if "Communities" not in index_text or "[[AGENTS]]" not in index_text:
        failures.append("obsidian index.md should catalog communities and schema links")
    # log is append-only across re-exports
    to_obsidian(graph, communities, str(vault_path), community_labels=labels, cohesion=cohesion)
    if (vault_path / "log.md").read_text(encoding="utf-8").count("## [") < 2:
        failures.append("obsidian log.md should append on re-export")

    # .obsidian/ static config (app/core-plugins/community-plugins/hotkeys) is a
    # one-time bootstrap a user is expected to customize directly in Obsidian;
    # simulate that and confirm a further re-export does not clobber it, while
    # graph.json (genuinely graph-derived) keeps being written successfully.
    user_marker = {"USER_EDITED_MARKER": True}
    (vault_path / ".obsidian" / "core-plugins.json").write_text(json.dumps(user_marker), encoding="utf-8")
    to_obsidian(graph, communities, str(vault_path), community_labels=labels, cohesion=cohesion)
    core_plugins_after = json.loads((vault_path / ".obsidian" / "core-plugins.json").read_text(encoding="utf-8"))
    if core_plugins_after != user_marker:
        failures.append("obsidian re-export should not overwrite user-edited core-plugins.json")
    if not (vault_path / ".obsidian" / "graph.json").exists():
        failures.append("obsidian re-export should still write graph.json")

    rerun_graph = build_from_json(extract(code_files))
    if graph.number_of_nodes() != rerun_graph.number_of_nodes():
        failures.append("incremental node count should be stable")
    if graph.number_of_edges() != rerun_graph.number_of_edges():
        failures.append("incremental edge count should be stable")
    _failures_assert(failures)


def test_ingest(tmp_path):
    failures = []
    cases = [
        {
            "name": "file created",
            "question": "what is attention?",
            "answer": "Attention is...",
            "checks": [lambda out, content: out.exists()],
        },
        {
            "name": "filename format",
            "question": "what connects A to B?",
            "answer": "They share...",
            "checks": [lambda out, content: out.name.startswith("query_"), lambda out, content: out.suffix == ".md"],
        },
        {
            "name": "frontmatter question",
            "question": "what is attention?",
            "answer": "Attention is softmax.",
            "checks": [
                lambda out, content: "question:" in content,
                lambda out, content: "attention" in content.lower(),
            ],
        },
        {
            "name": "frontmatter type",
            "question": "q",
            "answer": "a",
            "kwargs": {"query_type": "path_query"},
            "checks": [lambda out, content: 'type: "path_query"' in content],
        },
        {
            "name": "source nodes included",
            "question": "q",
            "answer": "a",
            "kwargs": {"source_nodes": ["AttentionLayer", "SoftmaxFunc"]},
            "checks": [
                lambda out, content: "AttentionLayer" in content,
                lambda out, content: "SoftmaxFunc" in content,
            ],
        },
        {
            "name": "source nodes capped",
            "question": "q",
            "answer": "a",
            "kwargs": {"source_nodes": [f"Node{index}" for index in range(20)]},
            "checks": [
                lambda out, content: next(
                    line for line in content.splitlines() if line.startswith("source_nodes:")
                ).count('"Node')
                == 10
            ],
        },
        {
            "name": "answer in body",
            "question": "what is the answer?",
            "answer": "The answer is forty-two.",
            "checks": [lambda out, content: "The answer is forty-two." in content],
        },
    ]
    for index, case in enumerate(cases):
        memory_dir = tmp_path / f"memory_{index}"
        output = save_query_result(case["question"], case["answer"], memory_dir, **case.get("kwargs", {}))
        content = output.read_text()
        for check_index, check in enumerate(case["checks"]):
            if not check(output, content):
                failures.append(f"{case['name']} check {check_index} failed for {output}")

    deep_memory = tmp_path / "deep" / "memory"
    if deep_memory.exists():
        failures.append("deep memory directory should not exist before save")
    save_query_result("q", "a", deep_memory)
    if not deep_memory.exists():
        failures.append("save_query_result should create memory directory")
    _failures_assert(failures)


def test_prs():
    failures = []
    old = datetime.now(timezone.utc) - timedelta(days=20)
    classify_cases = [
        ("ready", _make_pr(ci_status="SUCCESS", review_decision="", is_draft=False), "READY"),
        ("ci fail", _make_pr(ci_status="FAILURE"), "CI-FAIL"),
        ("changes requested", _make_pr(ci_status="SUCCESS", review_decision="CHANGES_REQUESTED"), "CHANGES-REQ"),
        ("draft", _make_pr(ci_status="SUCCESS", is_draft=True), "DRAFT"),
        ("stale", _make_pr(ci_status="SUCCESS", updated_at=old, is_draft=False), "STALE"),
        ("draft not stale", _make_pr(ci_status="SUCCESS", updated_at=old, is_draft=True), "DRAFT"),
        ("pending", _make_pr(ci_status="PENDING", is_draft=False, review_decision=""), "PENDING"),
        ("wrong base precedence", _make_pr(base_branch="master", ci_status="FAILURE"), "WRONG-BASE"),
    ]
    for name, pr, expected in classify_cases:
        actual = _classify(pr, base="v8")
        if actual != expected:
            failures.append(f"_classify {name}: expected {expected}, got {actual}")

    ci_cases = [
        ("empty rollup", [], "NONE"),
        ("failure conclusion", [{"conclusion": "FAILURE", "status": "COMPLETED"}], "FAILURE"),
        ("cancelled", [{"conclusion": "CANCELLED", "status": "COMPLETED"}], "FAILURE"),
        ("timed out", [{"conclusion": "TIMED_OUT", "status": "COMPLETED"}], "FAILURE"),
        ("in progress", [{"conclusion": None, "status": "IN_PROGRESS"}], "PENDING"),
        ("success", [{"conclusion": "SUCCESS", "status": "COMPLETED"}], "SUCCESS"),
        (
            "mixed",
            [
                {"conclusion": "SUCCESS", "status": "COMPLETED"},
                {"conclusion": "FAILURE", "status": "COMPLETED"},
            ],
            "FAILURE",
        ),
    ]
    for name, rollup, expected in ci_cases:
        actual = _parse_ci(rollup)
        if actual != expected:
            failures.append(f"_parse_ci {name}: expected {expected}, got {actual}")

    path_cases = [
        ("exact", "src/auth/api.py", "src/auth/api.py", True),
        ("graph longer boundary", "src/auth/api.py", "api.py", True),
        ("partial filename graph", "config.py", "g.py", False),
        ("partial filename pr", "g.py", "config.py", False),
        ("pr longer", "api.py", "src/auth/api.py", True),
    ]
    for name, graph_src, pr_file, expected in path_cases:
        actual = _path_match(graph_src, pr_file)
        if actual is not expected:
            failures.append(f"_path_match {name}: expected {expected}, got {actual}")

    impact_cases = [
        ("matching file", _prs_graph(), ["src/auth/api.py"], [0], 2),
        ("matching both files", _prs_graph(), ["src/auth/api.py", "src/utils/helpers.py"], [0, 1], 3),
        ("empty files", _prs_graph(), [], [], 0),
        ("no match", _prs_graph(), ["docs/README.md"], [], 0),
    ]
    duplicate_graph = nx.Graph()
    duplicate_graph.add_node("a1", source_file="src/auth/api.py", community=0)
    duplicate_graph.add_node("a2", source_file="src/admin/api.py", community=1)
    impact_cases.append(("no basename double count", duplicate_graph, ["src/auth/api.py"], [0], 1))
    repeated_graph = nx.Graph()
    repeated_graph.add_node("n1", source_file="src/auth/api.py", community=0)
    repeated_graph.add_node("n2", source_file="src/auth/api.py", community=0)
    impact_cases.append(("same graph file counted once", repeated_graph, ["src/auth/api.py", "api.py"], [0], 2))
    for name, graph, files, expected_comms, expected_nodes in impact_cases:
        comms, nodes = compute_pr_impact(files, graph)
        if comms != expected_comms or nodes != expected_nodes:
            failures.append(
                f"compute_pr_impact {name}: expected {(expected_comms, expected_nodes)}, got {(comms, nodes)}"
            )

    worktree_cases = [
        (
            "normal",
            0,
            "worktree /home/user/proj\nHEAD abc123\nbranch refs/heads/main\n\n"
            "worktree /home/user/proj-feature\nHEAD def456\nbranch refs/heads/feature-x\n\n",
            {"main": "/home/user/proj", "feature-x": "/home/user/proj-feature"},
        ),
        (
            "detached reset",
            0,
            "worktree /home/user/detached\nHEAD abc123\ndetached\n\n"
            "worktree /home/user/proj-feature\nHEAD def456\nbranch refs/heads/feature-x\n\n",
            {"feature-x": "/home/user/proj-feature"},
        ),
        ("empty", 0, "", {}),
        ("nonzero", 1, "", {}),
    ]
    for name, returncode, stdout, expected in worktree_cases:
        result = MagicMock(returncode=returncode, stdout=stdout)
        with patch("graph3d.prs.subprocess.run", return_value=result):
            actual = fetch_worktrees()
        if actual != expected:
            failures.append(f"fetch_worktrees {name}: expected {expected}, got {actual}")
    with patch("graph3d.prs.subprocess.run", side_effect=FileNotFoundError("git not found")):
        if fetch_worktrees() != {}:
            failures.append("fetch_worktrees should return empty dict on subprocess failure")

    formatted = format_prs_text(
        [
            _make_pr(number=101, title="Add awesome feature", base_branch="v8", expected_base="v8", ci_status="SUCCESS"),
            _make_pr(number=102, title="Fix flaky test", base_branch="v8", expected_base="v8", ci_status="FAILURE"),
            _make_pr(number=103, title="Wrong base PR", base_branch="master", expected_base="v8"),
        ],
        base="v8",
    )
    for required in ["Open PRs targeting v8: 2", "(1 on wrong base, not shown)", "#101", "Add awesome feature"]:
        if required not in formatted:
            failures.append(f"format_prs_text missing {required!r}")
    for required in ["#102", "Fix flaky test", "[READY]", "[CI-FAIL]"]:
        if required not in formatted:
            failures.append(f"format_prs_text missing {required!r}")
    if "#103" in formatted:
        failures.append("format_prs_text should filter wrong-base PR from body")
    empty_formatted = format_prs_text([], base="v8")
    if "Open PRs targeting v8: 0" not in empty_formatted or "(0 on wrong base, not shown)" not in empty_formatted:
        failures.append("format_prs_text empty list should include zero counts")

    default_branch_cases = [
        ("gh main", {"defaultBranchRef": {"name": "main"}}, None, None, "main"),
        ("git fallback", None, 0, "refs/remotes/origin/develop\n", "develop"),
        ("both fail", None, 1, "", "main"),
        ("empty gh fallback", {}, 0, "refs/remotes/origin/trunk\n", "trunk"),
    ]
    for name, gh_result, git_returncode, git_stdout, expected in default_branch_cases:
        git_result = MagicMock(returncode=git_returncode, stdout=git_stdout)
        with patch("graph3d.prs._gh", return_value=gh_result), patch(
            "graph3d.prs.subprocess.run", return_value=git_result
        ):
            actual = _detect_default_branch()
        if actual != expected:
            failures.append(f"_detect_default_branch {name}: expected {expected}, got {actual}")
    with patch("graph3d.prs._gh", return_value=None), patch(
        "graph3d.prs.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 5)
    ):
        if _detect_default_branch() != "main":
            failures.append("_detect_default_branch should return main on git timeout")

    label_cases = [
        (
            "basic grouping",
            {"nodes": [{"id": "a", "label": "Alpha", "community": 0}, {"id": "b", "label": "Beta", "community": 0}]},
            None,
            lambda labels: set(labels[0]) == {"Alpha", "Beta"},
        ),
        (
            "top n capped",
            {"nodes": [{"id": str(index), "label": f"Node{index}", "community": 0} for index in range(10)]},
            4,
            lambda labels: len(labels[0]) == 4,
        ),
        ("no community skipped", {"nodes": [{"id": "x", "label": "X"}]}, None, lambda labels: labels == {}),
        ("missing nodes", {}, None, lambda labels: labels == {}),
        ("empty nodes", {"nodes": []}, None, lambda labels: labels == {}),
    ]
    for name, data, top_n, check in label_cases:
        labels = build_community_labels(data) if top_n is None else build_community_labels(data, top_n=top_n)
        if not check(labels):
            failures.append(f"build_community_labels {name}: got {labels}")
    _failures_assert(failures)


def test_google_workspace(tmp_path, monkeypatch):
    failures = []
    shortcut_cases = [
        (
            "doc id",
            "Planning.gdoc",
            '{"url":"https://docs.google.com/document/d/doc-123/edit","doc_id":"doc-123","email":"me@example.com"}',
            {"file_id": "doc-123", "account": "me@example.com"},
        ),
        (
            "url id resource key",
            "Budget.gsheet",
            '{"url":"https://docs.google.com/spreadsheets/d/sheet-456/edit?resourcekey=key-1"}',
            {"file_id": "sheet-456", "resource_key": "key-1"},
        ),
    ]
    for name, filename, payload, expected in shortcut_cases:
        shortcut = tmp_path / filename
        shortcut.write_text(payload, encoding="utf-8")
        metadata = gw.read_google_shortcut(shortcut)
        for key, value in expected.items():
            if metadata.get(key) != value:
                failures.append(f"read_google_shortcut {name}: {key} expected {value}, got {metadata.get(key)}")

    doc_shortcut = tmp_path / "Planning.gdoc"
    doc_shortcut.write_text('{"url":"https://docs.google.com/document/d/doc-123/edit","doc_id":"doc-123"}', encoding="utf-8")

    original_run_gws_export = gw._run_gws_export

    def fake_doc_export(file_id, mime_type, output, resource_key=None):
        assert (file_id, mime_type, resource_key) == ("doc-123", "text/markdown", None)
        output.write_text("# Planning\n\nExported doc text.", encoding="utf-8")

    monkeypatch.setattr(gw, "_run_gws_export", fake_doc_export)
    doc_output = gw.convert_google_workspace_file(doc_shortcut, tmp_path / "converted_docs")
    if doc_output is None or doc_output.suffix != ".md":
        failures.append("gdoc conversion should produce markdown sidecar")
    else:
        doc_content = doc_output.read_text(encoding="utf-8")
        if 'source_type: "google_workspace"' not in doc_content or "# Planning" not in doc_content:
            failures.append("gdoc conversion should include frontmatter and exported content")

    sheet_shortcut = tmp_path / "Budget.gsheet"
    sheet_shortcut.write_text('{"doc_id":"sheet-456"}', encoding="utf-8")

    def fake_sheet_export(file_id, mime_type, output, resource_key=None):
        assert (
            file_id,
            mime_type,
            resource_key,
        ) == ("sheet-456", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", None)
        output.write_bytes(b"xlsx")

    monkeypatch.setattr(gw, "_run_gws_export", fake_sheet_export)
    sheet_output = gw.convert_google_workspace_file(
        sheet_shortcut,
        tmp_path / "converted_sheets",
        xlsx_to_markdown=lambda path: "## Sheet: Main\n\n| A |\n| --- |\n| 1 |",
    )
    if sheet_output is None or "## Sheet: Main" not in sheet_output.read_text(encoding="utf-8"):
        failures.append("gsheet conversion should use xlsx markdown callback")
    monkeypatch.setattr(gw, "_run_gws_export", original_run_gws_export)

    run_calls = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        run_calls.append((cmd, kwargs))
        return Result()

    monkeypatch.setattr(gw.shutil, "which", lambda name: "/usr/local/bin/gws")
    monkeypatch.setattr(gw.subprocess, "run", fake_run)
    output = tmp_path / "converted" / "doc.md"
    gw._run_gws_export("doc-123", "text/markdown", output)
    cmd, kwargs = run_calls[-1]
    if not output.parent.exists():
        failures.append("_run_gws_export should create output directory")
    if kwargs["cwd"] != output.parent.resolve():
        failures.append("_run_gws_export should use output directory as cwd")
    if cmd[:4] != ["/usr/local/bin/gws", "drive", "files", "export"] or cmd[-2:] != ["-o", "doc.md"]:
        failures.append(f"_run_gws_export command shape unexpected: {cmd}")

    gw._run_gws_export("doc-123", "text/markdown", output, resource_key="rk-1")
    params = json.loads(run_calls[-1][0][run_calls[-1][0].index("--params") + 1])
    if params != {"fileId": "doc-123", "mimeType": "text/markdown"}:
        failures.append("_run_gws_export should not send resource_key as query param")

    monkeypatch.setenv("GRAPH3D_GOOGLE_WORKSPACE", "yes")
    if not gw.google_workspace_enabled():
        failures.append("GRAPH3D_GOOGLE_WORKSPACE=yes should enable google workspace")
    monkeypatch.setenv("GRAPH3D_GOOGLE_WORKSPACE", "0")
    if gw.google_workspace_enabled():
        failures.append("GRAPH3D_GOOGLE_WORKSPACE=0 should disable google workspace")
    _failures_assert(failures)


def test_transcribe(tmp_path, monkeypatch):
    failures = []
    for extension, expected in [(".mp4", True), (".mp3", True), (".wav", True), (".mov", True), (".py", False)]:
        actual = extension in VIDEO_EXTENSIONS
        if actual is not expected:
            failures.append(f"VIDEO_EXTENSIONS {extension}: expected {expected}, got {actual}")

    prompt_cases = [
        ("no nodes", [], lambda prompt: "punctuation" in prompt.lower() or len(prompt) > 0),
        (
            "topic string",
            [{"label": "neural networks"}, {"label": "transformers"}, {"label": "attention"}],
            lambda prompt: ("neural networks" in prompt.lower() or "transformers" in prompt.lower())
            and "punctuation" in prompt.lower(),
        ),
        ("nodes without labels", [{"id": "1"}, {"id": "2", "label": ""}], lambda prompt: len(prompt) > 0),
    ]
    monkeypatch.delenv("GRAPH3D_WHISPER_PROMPT", raising=False)
    for name, nodes, check in prompt_cases:
        prompt = build_whisper_prompt(nodes)
        if not check(prompt):
            failures.append(f"build_whisper_prompt {name}: got {prompt!r}")
    monkeypatch.setenv("GRAPH3D_WHISPER_PROMPT", "Custom domain hint.")
    env_prompt = build_whisper_prompt([{"label": "Python"}, {"label": "FastAPI"}])
    if env_prompt != "Custom domain hint.":
        failures.append("GRAPH3D_WHISPER_PROMPT should override whisper prompt")
    monkeypatch.delenv("GRAPH3D_WHISPER_PROMPT", raising=False)

    cached_video = tmp_path / "lecture.mp4"
    cached_video.write_bytes(b"fake")
    out_dir = tmp_path / "transcripts"
    out_dir.mkdir()
    cached = out_dir / "lecture.txt"
    cached.write_text("Cached transcript content.")
    if transcribe(cached_video, output_dir=out_dir) != cached:
        failures.append("transcribe should return cached transcript path")

    force_video = tmp_path / "talk.mp4"
    force_video.write_bytes(b"fake")
    (out_dir / "talk.txt").write_text("Old transcript.")
    fake_segment = MagicMock(text="New transcript segment.")
    fake_info = MagicMock(language="en")
    fake_model = MagicMock()
    fake_model.transcribe.return_value = ([fake_segment], fake_info)
    with patch("graph3d.transcribe._get_whisper", return_value=lambda *args, **kwargs: fake_model):
        force_result = transcribe(force_video, output_dir=out_dir, force=True)
    if force_result.read_text() != "New transcript segment.":
        failures.append("transcribe force should rerun and overwrite cached transcript")

    missing_video = tmp_path / "clip.mp4"
    missing_video.write_bytes(b"fake")
    with patch("graph3d.transcribe._get_whisper", side_effect=ImportError("faster-whisper not installed")):
        with pytest.raises(ImportError):
            transcribe(missing_video, output_dir=tmp_path / "out")

    if transcribe_all([]) != []:
        failures.append("transcribe_all empty input should return empty list")
    all_results = transcribe_all([str(cached_video)], output_dir=out_dir)
    if len(all_results) != 1 or str(cached) not in all_results[0]:
        failures.append("transcribe_all should return cached paths")
    broken_video = tmp_path / "broken.mp4"
    broken_video.write_bytes(b"fake")
    with patch("graph3d.transcribe.transcribe", side_effect=RuntimeError("boom")):
        if transcribe_all([str(broken_video)], output_dir=tmp_path / "out") != []:
            failures.append("transcribe_all should skip failed files")
    _failures_assert(failures)


def test_wiki(tmp_path, capsys):
    failures = []
    communities = {0: ["n1", "n2"], 1: ["n3", "n4"]}
    labels = {0: "Parsing Layer", 1: "Rendering Layer"}
    cohesion = {0: 0.85, 1: 0.72}
    god_nodes_data = [{"id": "n1", "label": "parse", "degree": 2}]

    base_out = tmp_path / "base"
    count = to_wiki(
        _wiki_graph(),
        communities,
        base_out,
        community_labels=labels,
        cohesion=cohesion,
        god_nodes_data=god_nodes_data,
    )
    files = {
        "index": (base_out / "index.md").read_text(),
        "parsing": (base_out / "Parsing_Layer.md").read_text(),
        "rendering_path": base_out / "Rendering_Layer.md",
        "god": (base_out / "parse.md").read_text(),
    }
    checks = [
        ("index exists", (base_out / "index.md").exists()),
        ("article count", count == 3),
        ("community article parsing", (base_out / "Parsing_Layer.md").exists()),
        ("community article rendering", files["rendering_path"].exists()),
        ("god article exists", (base_out / "parse.md").exists()),
        ("index parsing link", "[[Parsing Layer]]" in files["index"]),
        ("index rendering link", "[[Rendering Layer]]" in files["index"]),
        ("index god link", "[[parse]]" in files["index"]),
        ("index god connections", "2 connections" in files["index"]),
        ("cross community link", "[[Rendering Layer]]" in files["parsing"]),
        ("cohesion shown", "cohesion 0.85" in files["parsing"]),
        ("audit extracted", "EXTRACTED" in files["parsing"]),
        ("audit inferred", "INFERRED" in files["parsing"]),
        ("god connections", "[[validate]]" in files["god"] or "[[render]]" in files["god"]),
        ("god community link", "[[Parsing Layer]]" in files["god"]),
        ("navigation footer", "[[index]]" in files["parsing"]),
        ("log exists", (base_out / "log.md").exists()),
        ("log parseable entry", "## [" in (base_out / "log.md").read_text(encoding="utf-8")),
    ]
    failures.extend(name for name, passed in checks if not passed)
    # log.md survives regenerate and appends
    to_wiki(
        _wiki_graph(),
        communities,
        base_out,
        community_labels=labels,
        cohesion=cohesion,
        god_nodes_data=god_nodes_data,
    )
    if (base_out / "log.md").read_text(encoding="utf-8").count("## [") < 2:
        failures.append("wiki log.md should append on re-export")

    bad_count = to_wiki(
        _wiki_graph(),
        communities,
        tmp_path / "bad_god",
        community_labels=labels,
        god_nodes_data=[{"id": "nonexistent", "label": "ghost", "degree": 99}],
    )
    if bad_count != 2:
        failures.append(f"missing god nodes should be skipped, got count {bad_count}")
    fallback_out = tmp_path / "fallback"
    to_wiki(_wiki_graph(), communities, fallback_out)
    if not (fallback_out / "Community_0.md").exists() or not (fallback_out / "Community_1.md").exists():
        failures.append("to_wiki should use fallback community filenames without labels")

    big_graph = nx.Graph()
    big_nodes = [f"n{index}" for index in range(30)]
    for node in big_nodes:
        big_graph.add_node(node, label=f"concept_{node}", file_type="code", source_file="a.py", community=0)
    for index in range(len(big_nodes) - 1):
        big_graph.add_edge(big_nodes[index], big_nodes[index + 1], relation="calls", confidence="EXTRACTED", weight=1.0)
    to_wiki(big_graph, {0: big_nodes}, tmp_path / "big", community_labels={0: "Big Community"})
    if "and 5 more nodes" not in (tmp_path / "big" / "Big_Community.md").read_text():
        failures.append("large community article should include truncation notice")

    no_attr_graph = nx.Graph()
    no_attr_graph.add_node("n1", label="parse", file_type="code", source_file="parser.py")
    no_attr_graph.add_node("n2", label="render", file_type="code", source_file="renderer.py")
    no_attr_graph.add_edge("n1", "n2", relation="references", confidence="INFERRED", weight=1.0)
    to_wiki(no_attr_graph, {0: ["n1"], 1: ["n2"]}, tmp_path / "no_attr_links", community_labels={0: "Parsing", 1: "Rendering"})
    if "[[Rendering]]" not in (tmp_path / "no_attr_links" / "Parsing.md").read_text():
        failures.append("cross-community links should work without node community attrs")

    god_no_attr_graph = nx.Graph()
    god_no_attr_graph.add_node("n1", label="parse", file_type="code", source_file="parser.py")
    god_no_attr_graph.add_node("n2", label="validate", file_type="code", source_file="parser.py")
    god_no_attr_graph.add_edge("n1", "n2", relation="calls", confidence="EXTRACTED", weight=1.0)
    to_wiki(
        god_no_attr_graph,
        {0: ["n1", "n2"]},
        tmp_path / "god_no_attr",
        community_labels={0: "Core Logic"},
        god_nodes_data=[{"id": "n1", "label": "parse", "degree": 1}],
    )
    if "[[Core Logic]]" not in (tmp_path / "god_no_attr" / "parse.md").read_text():
        failures.append("god node article should link community without node community attrs")

    stale_count = to_wiki(
        _wiki_graph(),
        {0: ["n1", "n2", "stale_ghost"], 1: ["n3", "n4"]},
        tmp_path / "stale_drop",
        community_labels=labels,
    )
    stale_article = (tmp_path / "stale_drop" / "Parsing_Layer.md").read_text()
    if stale_count != 2 or "parse" not in stale_article or "stale_ghost" in stale_article:
        failures.append("to_wiki should drop stale community nodes without crashing")
    with pytest.raises(ValueError, match="stale"):
        to_wiki(_wiki_graph(), {0: ["ghost1", "ghost2"], 1: ["ghost3"]}, tmp_path / "all_stale", community_labels=labels)
    to_wiki(_wiki_graph(), {0: ["n1", "stale1", "stale2"], 1: ["n3", "n4"]}, tmp_path / "stale_warn", community_labels=labels)
    err = capsys.readouterr().err
    if "2" not in err or "stale" not in err.lower():
        failures.append("stale node warning should include drop count and stale text")

    null_graph = nx.Graph()
    null_graph.add_node("n1", label="parse", file_type="code", source_file=None, community=0)
    null_graph.add_node("n2", label="validate", file_type="code", source_file="parser.py", community=0)
    null_graph.add_edge("n1", "n2", relation="calls", confidence="EXTRACTED", weight=1.0)
    null_out = tmp_path / "null_source"
    to_wiki(null_graph, {0: ["n1", "n2"]}, null_out, community_labels={0: "Parsing Layer"})
    if not (null_out / "index.md").exists():
        failures.append("community article should handle null source_file without TypeError")

    # Managed file ownership and conflicts: a human hand-edit of a previously
    # published wiki article must block the next regenerate rather than be
    # silently clobbered, and the whole bundle (including unrelated owned
    # files like index.md) must stay untouched when that conflict fires -
    # to_wiki() takes no expected_files, so publish_bundle()'s default owned-
    # file drift protection is in effect here, unlike graph3d's own machine-
    # only graph.json/report/analysis writers.
    hand_edited = (base_out / "Parsing_Layer.md").read_text(encoding="utf-8") + "\n\n## My own notes\nkeep this.\n"
    (base_out / "Parsing_Layer.md").write_text(hand_edited, encoding="utf-8")
    index_before = (base_out / "index.md").read_text(encoding="utf-8")
    try:
        to_wiki(
            _wiki_graph(),
            communities,
            base_out,
            community_labels=labels,
            cohesion=cohesion,
            god_nodes_data=god_nodes_data,
        )
        failures.append("re-exporting over a hand-edited wiki article should raise SnapshotConcurrencyError")
    except SnapshotConcurrencyError:
        pass
    if (base_out / "Parsing_Layer.md").read_text(encoding="utf-8") != hand_edited:
        failures.append("hand-edited wiki article must be preserved, not clobbered, on conflict")
    if (base_out / "index.md").read_text(encoding="utf-8") != index_before:
        failures.append("unrelated owned files must not be partially written when one owned file conflicts")
    _failures_assert(failures)


def test_claude_md(tmp_path, capsys):
    failures = []
    create_root = tmp_path / "create"
    create_root.mkdir()
    claude_install(create_root)
    target = create_root / "CLAUDE.md"
    if not target.exists() or _CLAUDE_MD_MARKER not in target.read_text():
        failures.append("claude_install should create CLAUDE.md with marker")
    content = target.read_text()
    for required in ["GRAPH_REPORT.md", "wiki/index.md", "graph3d update"]:
        if required not in content:
            failures.append(f"claude_install section missing {required}")

    append_root = tmp_path / "append"
    append_target = append_root / "CLAUDE.md"
    append_root.mkdir()
    append_target.write_text("# Existing content\n\nSome rules here.\n")
    claude_install(append_root)
    append_content = append_target.read_text()
    if "Existing content" not in append_content or _CLAUDE_MD_MARKER not in append_content:
        failures.append("claude_install should append without clobbering existing content")

    idempotent_root = tmp_path / "idempotent"
    idempotent_root.mkdir()
    claude_install(idempotent_root)
    capsys.readouterr()
    claude_install(idempotent_root)
    idempotent_content = (idempotent_root / "CLAUDE.md").read_text()
    idempotent_out = capsys.readouterr().out
    if idempotent_content.count(_CLAUDE_MD_MARKER) != 1:
        failures.append("claude_install should not duplicate graph3d section")
    if "already configured" not in idempotent_out:
        failures.append("second claude_install should print already configured")

    uninstall_root = tmp_path / "uninstall"
    uninstall_root.mkdir()
    claude_install(uninstall_root)
    claude_uninstall(uninstall_root)
    uninstall_target = uninstall_root / "CLAUDE.md"
    if uninstall_target.exists() and _CLAUDE_MD_MARKER in uninstall_target.read_text():
        failures.append("claude_uninstall should remove graph3d section")

    preserve_root = tmp_path / "preserve"
    preserve_root.mkdir()
    preserve_target = preserve_root / "CLAUDE.md"
    preserve_target.write_text("# My Project\n\nSome rules.\n")
    claude_install(preserve_root)
    claude_uninstall(preserve_root)
    preserve_content = preserve_target.read_text()
    if "My Project" not in preserve_content or "Some rules" not in preserve_content or _CLAUDE_MD_MARKER in preserve_content:
        failures.append("claude_uninstall should preserve non-graph3d content")

    no_op_root = tmp_path / "noop"
    no_op_root.mkdir()
    (no_op_root / "CLAUDE.md").write_text("# Other stuff\n")
    claude_uninstall(no_op_root)
    no_op_out = capsys.readouterr().out
    if "not found" not in no_op_out and "nothing to do" not in no_op_out:
        failures.append("claude_uninstall should report no-op when section missing")
    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    claude_uninstall(missing_root)
    missing_out = capsys.readouterr().out
    if "No CLAUDE.md" not in missing_out and "nothing to do" not in missing_out:
        failures.append("claude_uninstall should report no-op when file missing")

    settings_root = tmp_path / "settings"
    settings_root.mkdir()
    claude_install(settings_root)
    settings_path = settings_root / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text())
    hooks = settings.get("hooks", {}).get("PreToolUse", [])
    if not any(hook.get("matcher") == "Bash" for hook in hooks):
        failures.append("claude_install should create settings.json PreToolUse Bash hook")
    claude_install(settings_root)
    settings = json.loads(settings_path.read_text())
    hooks = settings.get("hooks", {}).get("PreToolUse", [])
    bash_hooks = [hook for hook in hooks if hook.get("matcher") == "Bash" and "graph3d" in str(hook)]
    if len(bash_hooks) != 1:
        failures.append("claude_install should not duplicate settings Bash hook")
    claude_uninstall(settings_root)
    if settings_path.exists():
        settings = json.loads(settings_path.read_text())
        hooks = settings.get("hooks", {}).get("PreToolUse", [])
        if any(hook.get("matcher") == "Bash" and "graph3d" in str(hook) for hook in hooks):
            failures.append("claude_uninstall should remove graph3d settings hook")
    _failures_assert(failures)


def test_benchmark(tmp_path, monkeypatch, capsys):
    failures = []
    graph = _benchmark_graph()
    token_cases = [
        ("matching", graph, "how does authentication work", 1, lambda tokens: tokens > 0),
        ("no match", graph, "xyzzy plugh zorkmid", 1, lambda tokens: tokens == 0),
        (
            "short non english",
            nx.Graph(),
            "\u524d\u7aef",
            1,
            lambda tokens: tokens > 0,
        ),
    ]
    token_cases[2][1].add_node("frontend", label="\u524d\u7aef", source_file="docs/\u524d\u7aef.md", source_location="L1", community=0)
    for name, token_graph, question, depth, check in token_cases:
        tokens = _query_subgraph_tokens(token_graph, question, depth=depth)
        if not check(tokens):
            failures.append(f"_query_subgraph_tokens {name}: got {tokens}")
    if _query_subgraph_tokens(graph, "authentication", depth=3) < _query_subgraph_tokens(graph, "authentication", depth=1):
        failures.append("_query_subgraph_tokens should expand neighbors with deeper BFS")

    graph_file = tmp_path / "graph.json"
    _write_graph(graph, graph_file)
    reduction = run_benchmark(str(graph_file), corpus_words=10_000)
    if "reduction_ratio" not in reduction or reduction["reduction_ratio"] <= 1.0:
        failures.append("run_benchmark should return reduction_ratio greater than 1")
    r1 = run_benchmark(str(graph_file), corpus_words=1_000)
    r2 = run_benchmark(str(graph_file), corpus_words=10_000)
    if abs(r2["corpus_tokens"] - r1["corpus_tokens"] * 10) > r1["corpus_tokens"]:
        failures.append("run_benchmark corpus_tokens should scale with corpus_words")
    per_question = run_benchmark(
        str(graph_file),
        corpus_words=5_000,
        questions=["how does authentication work", "what is the main entry"],
    )
    if len(per_question["per_question"]) < 1:
        failures.append("run_benchmark should include per_question rows")
    for row in per_question["per_question"]:
        for key in ["question", "query_tokens", "reduction"]:
            if key not in row:
                failures.append(f"per_question row missing {key}: {row}")
    estimated = run_benchmark(str(graph_file), corpus_words=None)
    if estimated["corpus_words"] <= 0:
        failures.append("run_benchmark should estimate corpus_words when omitted")
    if run_benchmark(str(tmp_path / "empty.json"), corpus_words=1_000) if False else False:
        failures.append("unreachable")
    empty_file = tmp_path / "empty.json"
    _write_graph(nx.Graph(), empty_file)
    if "error" not in run_benchmark(str(empty_file), corpus_words=1_000):
        failures.append("run_benchmark should report error on empty graph")
    counts = run_benchmark(str(graph_file), corpus_words=5_000)
    if counts["nodes"] != graph.number_of_nodes() or counts["edges"] != graph.number_of_edges():
        failures.append("run_benchmark should include node and edge counts")

    print_benchmark(counts)
    out = capsys.readouterr().out
    if "reduction" not in out.lower() or "x" not in out:
        failures.append("print_benchmark should print reduction text")
    print_benchmark({"error": "test error message"})
    if "test error message" not in capsys.readouterr().out:
        failures.append("print_benchmark should print error messages")

    real_stdout = sys.stdout
    try:
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        if _safe("\u2192", "->") != "\u2192" or _hr(5) != "\u2500" * 5:
            failures.append("_safe and _hr should keep unicode when stdout can encode it")
    finally:
        sys.stdout = real_stdout
    real_stdout = sys.stdout
    try:
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        if _safe("\u2192", "->") != "->" or _hr(5) != "-" * 5:
            failures.append("_safe and _hr should use ASCII fallback when stdout cannot encode unicode")
    finally:
        sys.stdout = real_stdout

    cp1252_stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", cp1252_stdout)
    print_benchmark(counts)
    cp1252_stdout.flush()
    written = cp1252_stdout.buffer.getvalue().decode("cp1252")
    if "reduction" not in written.lower() or "\u2500" in written or "\u2192" in written:
        failures.append("print_benchmark should survive cp1252 stdout with ASCII fallbacks")
    monkeypatch.setattr(sys, "stdout", sys.__stdout__)

    monkeypatch.setattr("graph3d.security._MAX_GRAPH_FILE_BYTES", 8)
    with pytest.raises(ValueError, match="exceeds"):
        run_benchmark(str(graph_file))
    _failures_assert(failures)


def test_build_from_json_legacy_entity_relationship_keys():
    """{"entities": [...], "relationships": [...]} must build identically to {"nodes": [...], "edges": [...]}.

    Covers the kg-contracts legacy-schema gap: prior to this, only the
    "links" -> "edges" remap existed; a top-level "entities"/"relationships"
    producer silently built an empty graph (0 nodes, 0 edges) with no error.
    """
    failures: list[str] = []
    extraction = {
        "entities": [
            {"id": "a", "file_type": "code", "source_file": "a.py"},
            {"id": "b", "file_type": "code", "source_file": "b.py"},
        ],
        "relationships": [{"source": "a", "target": "b", "relation": "calls"}],
    }
    G = build_from_json(extraction)
    if G.number_of_nodes() != 2:
        failures.append(f"expected 2 nodes from entities remap, got {G.number_of_nodes()}")
    if G.number_of_edges() != 1:
        failures.append(f"expected 1 edge from relationships remap, got {G.number_of_edges()}")

    # "links" still takes precedence when more than one legacy key is present.
    mixed = {
        "entities": [{"id": "only-in-entities", "file_type": "code"}],
        "nodes": [{"id": "a", "file_type": "code"}, {"id": "b", "file_type": "code"}],
        "links": [{"source": "a", "target": "b", "relation": "calls"}],
    }
    Gm = build_from_json(mixed)
    if set(Gm.nodes()) != {"a", "b"}:
        failures.append(f"nodes/links should take precedence over entities, got {set(Gm.nodes())}")
    _failures_assert(failures)


def test_build_from_json_strict_mode_and_find_dangling_edges():
    """strict=False (default) silently drops dangling edges unchanged; strict=True raises.

    find_dangling_edges() is the shared, standalone validator a caller (such
    as a private adapter wrapper) can use to pre-validate a "complete" graph's
    referential integrity before calling build_from_json at all - it must
    agree exactly with what build_from_json(strict=True) itself raises on.
    """
    failures: list[str] = []
    extraction = {
        "nodes": [{"id": "a", "file_type": "code"}],
        "edges": [{"source": "a", "target": "missing", "relation": "calls"}],
    }

    G = build_from_json(extraction)
    if G.number_of_nodes() != 1 or G.number_of_edges() != 0:
        failures.append("default strict=False must keep silently skipping dangling edges")

    dangling = find_dangling_edges(extraction)
    if len(dangling) != 1 or dangling[0]["target"] != "missing":
        failures.append(f"find_dangling_edges should report the one dangling edge, got {dangling}")

    try:
        build_from_json(extraction, strict=True)
        failures.append("strict=True should raise ValueError on a dangling edge")
    except ValueError as exc:
        if "1 edge" not in str(exc):
            failures.append(f"strict=True ValueError should mention the dangling edge count: {exc}")

    # A normalization-reconciled edge (case/punctuation variant of a real id)
    # is NOT dangling and must not trip strict mode.
    reconciled = {
        "nodes": [{"id": "Session_ValidateToken", "file_type": "code"}, {"id": "b", "file_type": "code"}],
        "edges": [{"source": "session-validatetoken", "target": "b", "relation": "calls"}],
    }
    if find_dangling_edges(reconciled):
        failures.append("normalization-reconcilable edge should not be reported dangling")
    Gr = build_from_json(reconciled, strict=True, directed=True, multigraph=True)
    if Gr.number_of_edges() != 1:
        failures.append("strict=True must keep normalization-reconciled edges")
    _failures_assert(failures)


def test_snapshot_publish_bundle_basic_and_concurrency(tmp_path):
    """Core publish_bundle contract: generation identity, flat mirror, CAS, stale-managed cleanup.

    This is the generic artifact-bundle publisher kg-snapshots work exposes
    for both graph3d's own multi-file publications (graph.json +
    GRAPH_REPORT.md + .graph3d_analysis.json) and external adapters (e.g. an
    HP11D PowerShell inventory writer going through its own thin Python
    publisher) that must not be able to silently clobber a concurrent write.
    """
    failures: list[str] = []
    out = tmp_path / "graph3d-out"

    r1 = publish_bundle(out, {"graph.json": '{"nodes": []}', ".graph3d_analysis.json": "{}"})
    if not isinstance(r1, PublishResult) or r1.previous_generation_id is not None:
        failures.append("first publish should have no previous_generation_id")
    if (out / "graph.json").read_text(encoding="utf-8") != '{"nodes": []}':
        failures.append("flat graph.json mirror should match published content")
    gen_dir1 = out / ".graph3d" / "generations" / r1.generation_id
    if not (gen_dir1 / "manifest.json").exists():
        failures.append("generation directory should contain manifest.json")
    current = read_current_generation(out)
    if not current or current["bundle_hash"] != r1.bundle_hash:
        failures.append("read_current_generation should reflect the just-published bundle_hash")

    # A file never published through publish_bundle must survive every later cleanup.
    (out / "user_notes.md").write_text("human-authored, not graph3d-managed", encoding="utf-8")

    r2 = publish_bundle(
        out, {"graph.json": '{"nodes": [1]}', "GRAPH_REPORT.md": "# report"},
        expected_current_hash=r1.bundle_hash,
    )
    if ".graph3d_analysis.json" not in r2.stale_flat_files_removed:
        failures.append("file dropped from the new bundle should be cleaned from the flat mirror")
    if (out / ".graph3d_analysis.json").exists():
        failures.append("stale managed file should no longer exist on disk")
    if not (out / "user_notes.md").exists():
        failures.append("non-graph3d-managed file must never be removed by stale cleanup")
    if (gen_dir1 / "graph.json").read_text(encoding="utf-8") != '{"nodes": []}':
        failures.append("prior generation directory must remain immutable")

    before_listing = sorted(p.name for p in out.iterdir())
    try:
        publish_bundle(out, {"graph.json": '{"nodes": [1,2,3]}'}, expected_current_hash=r1.bundle_hash)
        failures.append("stale expected_current_hash should raise SnapshotConcurrencyError")
    except SnapshotConcurrencyError:
        after_listing = sorted(p.name for p in out.iterdir())
        if before_listing != after_listing:
            failures.append("a failed concurrency check must not mutate output_dir at all")
        if read_current_generation(out)["generation_id"] != r2.generation_id:
            failures.append("current pointer must be unchanged after a failed concurrency check")

    r3 = publish_bundle(out, {"graph.json": "{}"}, write_flat_files=False, expected_current_hash=r2.bundle_hash)
    if r3.flat_files_written != ():
        failures.append("write_flat_files=False must report no flat files written")
    if (out / "graph.json").read_text(encoding="utf-8") != '{"nodes": [1]}':
        failures.append("write_flat_files=False must not touch the existing flat mirror")

    mani2 = read_generation_manifest(out, r2.generation_id)
    if mani2 is None or mani2["previous_generation"] != r1.generation_id:
        failures.append("manifest.json should chain previous_generation across publishes")

    with pytest.raises(ValueError):
        publish_bundle(out, {"../escape.json": "x"})
    with pytest.raises(ValueError):
        publish_bundle(out, {})
    _failures_assert(failures)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_snapshot_publish_bundle_expected_current_hash_empty_string_asserts_no_generation(tmp_path):
    """expected_current_hash="" asserts "no generation published yet" - the first-writer race guard.

    Two independent callers that both believe they are the first writer to a
    fresh output_dir (e.g. this engine racing an external HP11D adapter
    against a brand new output_dir) must not both succeed: only one can be
    first, and the other must observe that a generation now exists instead of
    silently clobbering current.json.
    """
    failures: list[str] = []
    out = tmp_path / "graph3d-out"

    r1 = publish_bundle(out, {"graph.json": "{}"}, expected_current_hash="")
    if r1.previous_generation_id is not None:
        failures.append("first writer with expected_current_hash='' should see no previous generation")

    try:
        publish_bundle(out, {"graph.json": "{}"}, expected_current_hash="")
        failures.append("a second 'first writer' with expected_current_hash='' must raise once a generation exists")
    except SnapshotConcurrencyError:
        current = read_current_generation(out)
        if current is None or current["generation_id"] != r1.generation_id:
            failures.append("a failed expected_current_hash='' assertion must not change the current generation")

    # None (the default) must still mean "no aggregate CAS check at all", unaffected by the new "" sentinel.
    r2 = publish_bundle(out, {"graph.json": '{"nodes": [1]}'})
    if r2.previous_generation_id != r1.generation_id:
        failures.append("expected_current_hash=None must still publish unconditionally")
    _failures_assert(failures)


def test_snapshot_publish_bundle_expected_files_validated_before_any_write(tmp_path):
    """expected_files is a generic per-path CAS guard, checked under the same lock before any write.

    Covers hash-match, None-for-expected-absence, and mismatch-on-either
    raising SnapshotConcurrencyError with zero filesystem mutation - mirrors
    the existing expected_current_hash "no mutation on failure" contract.
    """
    failures: list[str] = []
    out = tmp_path / "graph3d-out"

    r1 = publish_bundle(out, {"graph.json": '{"nodes": []}'})

    # Correct hash + correct expected-absence both succeed together.
    r2 = publish_bundle(
        out,
        {"graph.json": '{"nodes": [1]}', "wiki.html": "<html></html>"},
        expected_files={
            "graph.json": _sha256_text('{"nodes": []}'),
            "wiki.html": None,
        },
    )
    if r2.previous_generation_id != r1.generation_id:
        failures.append("matching expected_files assertions should allow the publish to proceed")

    before_listing = sorted(p.name for p in out.iterdir())
    try:
        publish_bundle(
            out,
            {"graph.json": '{"nodes": [1, 2]}'},
            expected_files={"graph.json": "0" * 64},
        )
        failures.append("a wrong expected_files hash must raise SnapshotConcurrencyError")
    except SnapshotConcurrencyError:
        after_listing = sorted(p.name for p in out.iterdir())
        if before_listing != after_listing:
            failures.append("a failed expected_files hash check must not mutate output_dir at all")
        if read_current_generation(out)["generation_id"] != r2.generation_id:
            failures.append("current pointer must be unchanged after a failed expected_files check")

    try:
        publish_bundle(
            out,
            {"graph.json": '{"nodes": [1, 2]}'},
            expected_files={"wiki.html": "0" * 64},  # wiki.html exists; asserting a wrong hash for it
        )
        failures.append("a wrong expected_files hash for an existing file must raise even if unrelated to `files`")
    except SnapshotConcurrencyError:
        pass

    try:
        publish_bundle(
            out,
            {"graph.json": '{"nodes": [1, 2]}'},
            expected_files={"does_not_exist.json": "0" * 64},
        )
        failures.append("expecting a present hash for an absent file must raise")
    except SnapshotConcurrencyError:
        pass
    _failures_assert(failures)


def test_snapshot_publish_bundle_owned_file_drift_protection_blocks_overwrite(tmp_path):
    """A flat file publish_bundle previously owned, then edited outside publish_bundle, must not be silently overwritten.

    This is the same-path user-edit scenario (not just an unrelated
    never-published file, already covered by the basic/concurrency test):
    editing a path the mechanism itself previously published must block the
    next publish touching that same path, unless explicitly acknowledged via
    expected_files.
    """
    failures: list[str] = []
    out = tmp_path / "graph3d-out"

    r1 = publish_bundle(out, {"graph.json": '{"nodes": []}'})

    drifted_content = "human-edited-graph-content"
    (out / "graph.json").write_text(drifted_content, encoding="utf-8")

    try:
        publish_bundle(out, {"graph.json": '{"nodes": [1]}'})
        failures.append("overwriting a drifted owned file must raise SnapshotConcurrencyError")
    except SnapshotConcurrencyError:
        if (out / "graph.json").read_text(encoding="utf-8") != drifted_content:
            failures.append("a blocked overwrite must leave the human edit completely untouched")
        if read_current_generation(out)["generation_id"] != r1.generation_id:
            failures.append("a blocked overwrite must not advance the current generation")

    # Explicit acknowledgment of the exact drifted hash is the sanctioned override.
    r2 = publish_bundle(
        out,
        {"graph.json": '{"nodes": [1]}'},
        expected_files={"graph.json": _sha256_text(drifted_content)},
    )
    if (out / "graph.json").read_text(encoding="utf-8") != '{"nodes": [1]}':
        failures.append("an acknowledged drift override should proceed with the new publish content")
    if r2.previous_generation_id != r1.generation_id:
        failures.append("the overriding publish should still chain from the prior generation")
    _failures_assert(failures)


def test_snapshot_publish_bundle_owned_file_drift_protection_blocks_stale_removal(tmp_path):
    """A drifted owned file about to be stale-cleaned (dropped from `files`) must not be silently deleted."""
    failures: list[str] = []
    out = tmp_path / "graph3d-out"

    r1 = publish_bundle(out, {"graph.json": '{"nodes": []}', "report.md": "# r1"})

    drifted_report = "# human notes appended after publish"
    (out / "report.md").write_text(drifted_report, encoding="utf-8")

    try:
        # report.md is dropped from `files` here, which would normally trigger stale cleanup.
        publish_bundle(out, {"graph.json": '{"nodes": [1]}'})
        failures.append("stale-removing a drifted owned file must raise SnapshotConcurrencyError")
    except SnapshotConcurrencyError:
        if not (out / "report.md").exists():
            failures.append("a blocked stale-removal must not delete the human-edited file")
        if (out / "report.md").read_text(encoding="utf-8") != drifted_report:
            failures.append("a blocked stale-removal must leave the human edit content untouched")
        if (out / "graph.json").read_text(encoding="utf-8") != '{"nodes": []}':
            failures.append("a blocked publish must not partially write graph.json either")
        if read_current_generation(out)["generation_id"] != r1.generation_id:
            failures.append("a blocked stale-removal must not advance the current generation")

    r2 = publish_bundle(
        out,
        {"graph.json": '{"nodes": [1]}'},
        expected_files={"report.md": _sha256_text(drifted_report)},
    )
    if (out / "report.md").exists():
        failures.append("an acknowledged drift override should allow the stale removal to proceed")
    if "report.md" not in r2.stale_flat_files_removed:
        failures.append("the acknowledged removal should be reported in stale_flat_files_removed")
    _failures_assert(failures)


def test_snapshot_publish_bundle_legacy_adoption_of_pre_existing_unowned_files(tmp_path):
    """First-ever publish_bundle call for an output_dir that already has raw, non-publish_bundle files.

    Mirrors the HP11D adapter scenario: graph3d-out/graph.json and a sidecar
    already exist on disk (written by some older, non-publish_bundle-aware
    writer), and the caller supersedes them with its first publish_bundle
    call, supplying their real current hashes via expected_files as a
    deliberate adoption contract - plus None for a brand new file that must
    not already exist. Paths with no previous-generation manifest entry are
    never subject to the automatic owned-file drift check (there is no
    "previous manifest" at all on a directory's first publish_bundle call),
    so this succeeds without any special-cased bypass; expected_files alone
    is what gives the caller real protection against a wrong assumption.
    """
    failures: list[str] = []
    out = tmp_path / "graph3d-out"
    out.mkdir(parents=True)

    legacy_graph = '{"nodes": [{"id": "legacy"}], "links": []}'
    legacy_sidecar = '{"communities": 3}'
    (out / "graph.json").write_text(legacy_graph, encoding="utf-8")
    (out / "sidecar.json").write_text(legacy_sidecar, encoding="utf-8")

    result = publish_bundle(
        out,
        {
            "graph.json": '{"nodes": [{"id": "legacy"}, {"id": "new"}], "links": []}',
            "sidecar.json": '{"communities": 4}',
            "wiki.html": "<html>new</html>",
        },
        expected_files={
            "graph.json": _sha256_text(legacy_graph),
            "sidecar.json": _sha256_text(legacy_sidecar),
            "wiki.html": None,
        },
    )
    if result.previous_generation_id is not None:
        failures.append("the first-ever publish_bundle call for a directory should see no previous generation")
    if "new" not in (out / "graph.json").read_text(encoding="utf-8"):
        failures.append("the adopted publish should have written the new graph.json content")
    if not (out / "wiki.html").exists():
        failures.append("the brand new file asserted absent via expected_files should now exist")

    # A second, separate pre-existing directory: a wrong adoption hash must still raise,
    # proving expected_files is independently enforced regardless of ownership history.
    out2 = tmp_path / "graph3d-out-2"
    out2.mkdir(parents=True)
    (out2 / "graph.json").write_text(legacy_graph, encoding="utf-8")
    try:
        publish_bundle(
            out2,
            {"graph.json": '{"nodes": []}'},
            expected_files={"graph.json": _sha256_text("not-the-real-legacy-content")},
        )
        failures.append("a wrong adoption hash for a never-owned pre-existing file must still raise")
    except SnapshotConcurrencyError:
        if (out2 / "graph.json").read_text(encoding="utf-8") != legacy_graph:
            failures.append("a failed adoption must leave the pre-existing legacy file untouched")
    _failures_assert(failures)


@pytest.mark.parametrize("operation", ["watch", "cluster-only", "extract", "extract-no-cluster"])
def test_core_publishers_do_not_write_before_publication(tmp_path, monkeypatch, operation):
    import graph3d.__main__ as mainmod
    import graph3d.snapshot as snapshots
    from graph3d.watch import _rebuild_code

    root = tmp_path / "workspace"
    root.mkdir()
    source = root / "app.py"
    source.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    assert _rebuild_code(root)
    assert not (unrelated / "graph3d-out").exists()
    out = root / "graph3d-out"
    before = {name: (out / name).read_bytes() for name in (
        "graph.json", "GRAPH_REPORT.md", ".graph3d_analysis.json", "graph.html",
    )}
    pointer = read_current_generation(out)
    source.write_text("def alpha():\n    return beta()\n\ndef beta():\n    return 2\n", encoding="utf-8")

    def reject(*args, **kwargs):
        raise SnapshotConcurrencyError("fixture publication conflict")

    monkeypatch.setattr(snapshots, "publish_bundle", reject)
    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    if operation == "watch":
        assert not _rebuild_code(root)
    else:
        args = ["graph3d", operation, str(root), "--no-viz"]
        if operation.startswith("extract"):
            monkeypatch.setenv("ANTHROPIC_API_KEY", "contract-fixture")
            monkeypatch.setattr("graph3d.llm.extract_corpus_parallel", lambda *a, **k: {
                "nodes": [], "edges": [], "hyperedges": [], "input_tokens": 0, "output_tokens": 0,
            })
            args = ["graph3d", "extract", str(root), "--backend", "claude"]
            if operation == "extract-no-cluster":
                args.append("--no-cluster")
        monkeypatch.setattr(sys, "argv", args)
        with pytest.raises(SnapshotConcurrencyError, match="fixture publication conflict"):
            mainmod.main()
    assert {name: (out / name).read_bytes() for name in before} == before
    assert read_current_generation(out) == pointer
    assert not (unrelated / "graph3d-out").exists()


def test_watch_uses_precomputation_baseline_for_concurrent_raw_writers(tmp_path, monkeypatch):
    import graph3d.cluster as cluster_mod
    from graph3d.watch import _rebuild_code

    source = tmp_path / "app.py"
    source.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    assert _rebuild_code(tmp_path)
    out = tmp_path / "graph3d-out"
    graph_path = out / "graph.json"
    accepted = read_current_generation(out)
    report = (out / "GRAPH_REPORT.md").read_bytes()
    external = json.loads(graph_path.read_bytes())
    external["concurrent_writer"] = "preserve this edit"
    external_bytes = json.dumps(external).encode()
    real_cluster = cluster_mod.cluster

    def racing_cluster(graph, *args, **kwargs):
        graph_path.write_bytes(external_bytes)
        return real_cluster(graph, *args, **kwargs)

    source.write_text("def alpha():\n    return beta()\n\ndef beta():\n    return 2\n", encoding="utf-8")
    monkeypatch.setattr(cluster_mod, "cluster", racing_cluster)
    assert not _rebuild_code(tmp_path)
    assert graph_path.read_bytes() == external_bytes
    assert (out / "GRAPH_REPORT.md").read_bytes() == report
    assert read_current_generation(out) == accepted
