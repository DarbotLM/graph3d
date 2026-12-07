# MCP stdio server - exposes graph query tools to Claude and other agents
from __future__ import annotations
import json
import math
import re
import sys
from pathlib import Path
import networkx as nx
from networkx.readwrite import json_graph
from graph3d.affected import format_affected
from graph3d.mcp_contracts import REQUIRED_PROMPTS, REQUIRED_RESOURCES, REQUIRED_TOOLS, SCHEMA_VERSION
from graph3d.security import sanitize_label, check_graph_file_size_cap
from graph3d.build import edge_data
from graph3d import terminology

try:
    import jieba as _jieba  # type: ignore[import-untyped]
except ImportError:
    _jieba = None


class GraphLoadError(ValueError):
    """A graph could not be read or decoded."""


def _load_graph(graph_path: str) -> nx.Graph:
    try:
        resolved = Path(graph_path).resolve()
        if resolved.suffix != ".json":
            raise ValueError(f"Graph path must be a .json file, got: {graph_path!r}")
        if not resolved.exists():
            raise FileNotFoundError(f"Graph file not found: {resolved}")
        check_graph_file_size_cap(resolved)
        safe = resolved
        data = json.loads(safe.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Graph JSON must be an object")
        if "links" not in data and "edges" in data:
            data = dict(data, links=data["edges"])
        data = {**data, "directed": True}
        try:
            return json_graph.node_link_graph(data, edges="links")
        except TypeError:
            return json_graph.node_link_graph(data)
    except json.JSONDecodeError as exc:
        raise GraphLoadError(
            f"graph.json is corrupted ({exc}). Re-run /graph3d to rebuild."
        ) from exc
    except (OSError, ValueError, TypeError, KeyError, nx.NetworkXError) as exc:
        raise GraphLoadError(str(exc)) from exc


def _is_graph3d_out_graph(path: str | Path) -> bool:
    resolved = Path(path).resolve()
    if resolved.name != "graph.json":
        return False
    return resolved.parent.name == "graph3d-out"


def _communities_from_graph(G: nx.Graph) -> dict[int, list[str]]:
    """Reconstruct community dict from community property stored on nodes."""
    communities: dict[int, list[str]] = {}
    for node_id, data in G.nodes(data=True):
        cid = data.get("community")
        if cid is not None:
            communities.setdefault(int(cid), []).append(node_id)
    return communities


def _strip_diacritics(text: str) -> str:
    import unicodedata
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _search_tokens(text: str) -> list[str]:
    """Split text into word tokens, stripping punctuation and diacritics."""
    return re.findall(r"\w+", _strip_diacritics(str(text)).lower())


def _has_chinese(text: str) -> bool:
    return any("一" <= ch <= "鿿" for ch in text)


def _segment_chinese(text: str) -> list[str]:
    """Segment Chinese text and keep the original term for exact matching."""
    if _jieba is not None:
        segments = [w for w in _jieba.cut(text) if len(w.strip()) > 0]
    else:
        segments = [text[i:i + 2] for i in range(len(text) - 1)] or [text]
    if len(text) > 1 and text not in segments:
        segments.append(text)
    return segments


def _is_searchable(term: str) -> bool:
    """True if term is Chinese, non-English, or an English word longer than 2 chars."""
    if all("a" <= ch <= "z" for ch in term):
        return len(term) > 2
    return True


def _query_terms(question: str) -> list[str]:
    """Split a query into searchable terms, segmenting Chinese text."""
    terms: list[str] = []
    for raw in question.split():
        if _has_chinese(raw):
            for seg in _segment_chinese(raw.lower().strip()):
                seg = seg.strip()
                if seg and _is_searchable(seg):
                    terms.append(seg)
        else:
            # Strip punctuation without touching Unicode characters (avoid NFKD mangling non-Latin scripts)
            for tok in re.findall(r"\w+", raw.lower()):
                if _is_searchable(tok):
                    terms.append(tok)
    return terms


_EXACT_MATCH_BONUS = 1000.0
_PREFIX_MATCH_BONUS = 100.0
_SUBSTRING_MATCH_BONUS = 1.0
_SOURCE_MATCH_BONUS = 0.5


def _compute_idf(G: nx.Graph, terms: list[str]) -> dict[str, float]:
    """IDF weights for query terms, cached in G.graph['_idf_cache'].

    Common terms like 'error' or 'exception' that match hundreds of nodes get
    low weights; rare identifiers like 'FooBarService' get high weights.
    Cache is stored on the graph object itself so it auto-invalidates when
    _maybe_reload() replaces G with a new object.
    """
    cache: dict[str, float] = G.graph.setdefault("_idf_cache", {})
    N = G.number_of_nodes() or 1
    uncached = [t for t in terms if t not in cache]
    if uncached:
        df: dict[str, int] = {t: 0 for t in uncached}
        for _, data in G.nodes(data=True):
            norm_label = (
                data.get("norm_label") or _strip_diacritics(data.get("label") or "")
            ).lower()
            for t in uncached:
                if t in norm_label:
                    df[t] += 1
        for t in uncached:
            cache[t] = math.log(1 + N / (1 + df[t]))
    return {t: cache.get(t, math.log(1 + N)) for t in terms}


def _score_nodes(G: nx.Graph, terms: list[str]) -> list[tuple[float, str]]:
    scored = []
    norm_terms = [tok for t in terms for tok in _search_tokens(t)]
    idf = _compute_idf(G, norm_terms)
    for nid, data in G.nodes(data=True):
        norm_label = data.get("norm_label") or _strip_diacritics(data.get("label") or "").lower()
        bare_label = norm_label.rstrip("()")
        source = (data.get("source_file") or "").lower()
        score = 0.0
        for t in norm_terms:
            w = idf.get(t, 1.0)
            # Three-tier precedence: exact > prefix > substring (take the
            # strongest tier per term so a single term cannot double-count).
            if t == norm_label or t == bare_label:
                score += _EXACT_MATCH_BONUS * w
            elif norm_label.startswith(t) or bare_label.startswith(t):
                score += _PREFIX_MATCH_BONUS * w
            elif t in norm_label:
                score += _SUBSTRING_MATCH_BONUS * w
            if t in source:
                score += _SOURCE_MATCH_BONUS * w
        if score > 0:
            scored.append((score, nid))
    return sorted(scored, reverse=True)


def _pick_seeds(scored: list[tuple[float, str]], max_k: int = 3, gap_ratio: float = 0.2) -> list[str]:
    """Select BFS seed nodes, stopping when score drops too far below the top.

    Prevents high-frequency noise terms (error, exception) from stealing seed
    slots from a dominant identifier match. When FooBarService scores 1000 and
    error nodes score 1.0, only FooBarService is seeded — the score gap is 99.9%
    which is well above the 20% threshold that would allow additional seeds.
    """
    if not scored:
        return []
    top_score = scored[0][0]
    seeds = []
    for score, nid in scored[:max_k]:
        if seeds and score < top_score * gap_ratio:
            break
        seeds.append(nid)
    return seeds


_CONTEXT_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("call", ("call", "calls", "called", "invoke", "invokes", "invoked")),
    ("import", ("import", "imports", "imported", "module", "modules")),
    ("field", ("field", "fields", "member", "members", "property", "properties")),
    ("parameter_type", ("parameter", "parameters", "param", "params", "argument", "arguments")),
    ("return_type", ("return", "returns", "returned")),
    ("generic_arg", ("generic", "generics", "template", "templates")),
)


_CONTEXT_FILTER_ALIASES: dict[str, str] = {
    "param": "parameter_type",
    "params": "parameter_type",
    "parameter": "parameter_type",
    "parameters": "parameter_type",
    "argument": "parameter_type",
    "arguments": "parameter_type",
    "arg": "parameter_type",
    "args": "parameter_type",
    "return": "return_type",
    "returns": "return_type",
    "returned": "return_type",
    "generic": "generic_arg",
    "generics": "generic_arg",
    "template": "generic_arg",
    "templates": "generic_arg",
    "annotation": "attribute",
    "annotations": "attribute",
    "decorator": "attribute",
    "decorators": "attribute",
    "calls": "call",
    "called": "call",
    "invoke": "call",
    "invocation": "call",
    "fields": "field",
    "property": "field",
    "properties": "field",
    "member": "field",
    "members": "field",
    "imports": "import",
    "imported": "import",
    "module": "import",
    "modules": "import",
    "exports": "export",
    "exported": "export",
}


def _normalize_context_filters(filters: list[str] | None) -> list[str]:
    if not filters:
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for value in filters:
        key = _strip_diacritics(str(value)).strip().lower()
        if not key:
            continue
        key = _CONTEXT_FILTER_ALIASES.get(key, key)
        if key not in seen:
            seen.add(key)
            normalized.append(key)
    return normalized


def _infer_context_filters(question: str) -> list[str]:
    lowered = {
        _strip_diacritics(token).lower()
        for token in question.replace("?", " ").replace(",", " ").split()
    }
    inferred: list[str] = []
    for context, hints in _CONTEXT_HINTS:
        if any(hint in lowered for hint in hints):
            inferred.append(context)
    return inferred


def _resolve_context_filters(question: str, explicit_filters: list[str] | None = None) -> tuple[list[str], str | None]:
    normalized = _normalize_context_filters(explicit_filters)
    if normalized:
        return normalized, "explicit"
    inferred = _infer_context_filters(question)
    if inferred:
        return inferred, "heuristic"
    return [], None


def _filter_graph_by_context(G: nx.Graph, context_filters: list[str] | None) -> nx.Graph:
    filters = set(_normalize_context_filters(context_filters))
    if not filters:
        return G
    H = G.__class__()
    H.add_nodes_from(G.nodes(data=True))
    if isinstance(G, (nx.MultiGraph, nx.MultiDiGraph)):
        for u, v, key, data in G.edges(keys=True, data=True):
            if data.get("context") in filters:
                H.add_edge(u, v, key=key, **data)
    else:
        for u, v, data in G.edges(data=True):
            if data.get("context") in filters:
                H.add_edge(u, v, **data)
    return H


def _filter_graph_by_relations(G: nx.Graph, relations: set[str] | None) -> nx.Graph:
    """Keep only edges whose ``relation`` is in ``relations`` (all nodes retained).

    Used for friendly-word query narrowing, e.g. "dataflow" -> {calls, imports, ...}.
    Returns the original graph unchanged when ``relations`` is empty/None.
    """
    if not relations:
        return G
    rels = {str(r).lower() for r in relations}
    H = G.__class__()
    H.add_nodes_from(G.nodes(data=True))
    if isinstance(G, (nx.MultiGraph, nx.MultiDiGraph)):
        for u, v, key, data in G.edges(keys=True, data=True):
            if str(data.get("relation", "")).lower() in rels:
                H.add_edge(u, v, key=key, **data)
    else:
        for u, v, data in G.edges(data=True):
            if str(data.get("relation", "")).lower() in rels:
                H.add_edge(u, v, **data)
    return H


def _bfs(G: nx.Graph, start_nodes: list[str], depth: int) -> tuple[set[str], list[tuple]]:
    # Compute hub threshold: nodes above this degree are not expanded as transit.
    # p99 of degree distribution, floored at 50 to avoid over-blocking small graphs.
    degrees = [G.degree(n) for n in G.nodes()]
    if degrees:
        degrees_sorted = sorted(degrees)
        p99_idx = int(len(degrees_sorted) * 0.99)
        hub_threshold = max(50, degrees_sorted[p99_idx])
    else:
        hub_threshold = 50
    seed_set = set(start_nodes)
    visited: set[str] = set(start_nodes)
    frontier = set(start_nodes)
    edges_seen: list[tuple] = []
    for _ in range(depth):
        next_frontier: set[str] = set()
        for n in frontier:
            # Don't expand through high-degree hubs (except seeds - a hub that
            # is the starting node should still be explored).
            if n not in seed_set and G.degree(n) >= hub_threshold:
                continue
            for neighbor in G.neighbors(n):
                if neighbor not in visited:
                    next_frontier.add(neighbor)
                    edges_seen.append((n, neighbor))
        visited.update(next_frontier)
        frontier = next_frontier
    return visited, edges_seen


def _dfs(G: nx.Graph, start_nodes: list[str], depth: int) -> tuple[set[str], list[tuple]]:
    degrees = [G.degree(n) for n in G.nodes()]
    if degrees:
        degrees_sorted = sorted(degrees)
        p99_idx = int(len(degrees_sorted) * 0.99)
        hub_threshold = max(50, degrees_sorted[p99_idx])
    else:
        hub_threshold = 50
    seed_set = set(start_nodes)
    visited: set[str] = set()
    edges_seen: list[tuple] = []
    stack = [(n, 0) for n in reversed(start_nodes)]
    while stack:
        node, d = stack.pop()
        if node in visited or d > depth:
            continue
        visited.add(node)
        if node not in seed_set and G.degree(node) >= hub_threshold:
            continue
        for neighbor in G.neighbors(node):
            if neighbor not in visited:
                stack.append((neighbor, d + 1))
                edges_seen.append((node, neighbor))
    return visited, edges_seen


def _subgraph_to_text(G: nx.Graph, nodes: set[str], edges: list[tuple], token_budget: int = 2000, *, seeds: list[str] | None = None) -> str:
    """Render subgraph as text, cutting at token_budget (approx 3 chars/token).

    seeds: exact-match nodes rendered first before the degree-sorted expansion,
    so the queried symbol always appears at the top of the output.
    """
    char_budget = token_budget * 3
    lines = []
    seed_set = set(seeds or [])
    ordered = [n for n in (seeds or []) if n in nodes] + \
              sorted(nodes - seed_set, key=lambda n: G.degree(n), reverse=True)
    for nid in ordered:
        d = G.nodes[nid]
        # Every LLM-derived field passes through sanitize_label before being
        # concatenated into MCP tool output (F-010): an attacker who controls a
        # corpus document can otherwise inject ANSI escapes, fake graph3d-out
        # log lines, or prompt-injection markup into the model's context via
        # source_file / source_location / community.
        line = (
            f"NODE {sanitize_label(d.get('label', nid))} "
            f"[src={sanitize_label(str(d.get('source_file', '')))} "
            f"loc={sanitize_label(str(d.get('source_location', '')))} "
            f"community={sanitize_label(str(d.get('community', '')))}]"
        )
        lines.append(line)
    for u, v in edges:
        if u in nodes and v in nodes:
            raw = G[u][v]
            d = next(iter(raw.values()), {}) if isinstance(G, (nx.MultiGraph, nx.MultiDiGraph)) else raw
            context = d.get("context")
            context_suffix = f" context={sanitize_label(str(context))}" if context else ""
            line = (
                f"EDGE {sanitize_label(G.nodes[u].get('label', u))} "
                f"--{sanitize_label(str(d.get('relation', '')))} "
                f"[{sanitize_label(str(d.get('confidence', '')))}{context_suffix}]--> "
                f"{sanitize_label(G.nodes[v].get('label', v))}"
            )
            lines.append(line)
    output = "\n".join(lines)
    if len(output) > char_budget:
        cut_at = output[:char_budget].rfind("\n")
        cut_at = cut_at if cut_at > 0 else char_budget
        total_nodes = sum(1 for l in lines if l.startswith("NODE "))
        shown_nodes = output[:cut_at].count("\nNODE ") + (1 if output.startswith("NODE ") else 0)
        cut_count = total_nodes - shown_nodes
        output = (
            output[:cut_at]
            + f"\n... (truncated — {cut_count} more nodes cut by ~{token_budget}-token budget."
            f" Narrow with context_filter=['call'] or use get_node for a specific symbol)"
        )
    return output


def _query_graph_text(
    G: nx.Graph,
    question: str,
    *,
    mode: str = "bfs",
    depth: int = 3,
    token_budget: int = 2000,
    context_filters: list[str] | None = None,
    relations: set[str] | None = None,
) -> str:
    terms = _query_terms(question)
    scored = _score_nodes(G, terms)
    start_nodes = _pick_seeds(scored)
    if not start_nodes:
        return "No matching nodes found."
    resolved_filters, filter_source = _resolve_context_filters(question, context_filters)
    traversal_graph = _filter_graph_by_context(G, resolved_filters)

    # Friendly-word relation narrowing: explicit `relations` wins; otherwise infer
    # predicate-group words from the question ("dataflow" -> {calls, imports, ...}).
    rel_explicit = relations is not None
    rel_set = relations if rel_explicit else terminology.relations_in_query(question)
    applied_relations: set[str] = set()
    if rel_set:
        rel_graph = _filter_graph_by_relations(traversal_graph, rel_set)
        rel_nodes, rel_edges = (
            _dfs(rel_graph, start_nodes, depth) if mode == "dfs"
            else _bfs(rel_graph, start_nodes, depth)
        )
        # Auto-inferred filters degrade gracefully: if they isolate the seeds
        # (no expansion), fall back to the unfiltered traversal.
        if rel_explicit or len(rel_nodes) > len(set(start_nodes)):
            traversal_graph, nodes, edges, applied_relations = rel_graph, rel_nodes, rel_edges, rel_set
        else:
            nodes, edges = (
                _dfs(traversal_graph, start_nodes, depth) if mode == "dfs"
                else _bfs(traversal_graph, start_nodes, depth)
            )
    else:
        nodes, edges = (
            _dfs(traversal_graph, start_nodes, depth) if mode == "dfs"
            else _bfs(traversal_graph, start_nodes, depth)
        )

    header_parts = [
        f"Traversal: {mode.upper()} depth={depth}",
        f"Start: {[G.nodes[n].get('label', n) for n in start_nodes]}",
    ]
    if resolved_filters:
        header_parts.append(f"Context: {', '.join(resolved_filters)} ({filter_source})")
    if applied_relations:
        header_parts.append(f"Relations: {', '.join(sorted(applied_relations))}")
    header_parts.append(f"{len(nodes)} nodes found")
    header = " | ".join(header_parts) + "\n\n"
    return header + _subgraph_to_text(traversal_graph, nodes, edges, token_budget)


def make_view_state(
    focus: str | None = None,
    *,
    focus_depth: int = 1,
    cluster_only: int | str | None = None,
    slice_mode: str = "all",
    layer: int = 50,
    thickness: int = 18,
    source: str | None = None,
    dest: str | None = None,
    hidden_patterns: list[str] | None = None,
    lod_level: str = "auto",
) -> dict:
    """Build a ``graph3d.viewstate/1`` payload that the 3dkg renderer accepts.

    Lets an agent steer the human bitdot-cube view (focus a node, open a slice,
    highlight a source->destination path) from a query result.
    """
    return {
        "schema": "graph3d.viewstate/1",
        "focus_node": focus,
        "focus_depth": int(focus_depth),
        "cluster_only": cluster_only,
        "slice": {"mode": slice_mode, "layer": int(layer), "thickness": int(thickness)},
        "highlight_path": ({"source": source, "dest": dest} if source and dest else None),
        "hidden_patterns": list(hidden_patterns or []),
        "camera": None,
        "lod_level": lod_level,
    }


def build_query_subgraph(
    G: nx.Graph,
    question: str,
    *,
    depth: int = 2,
    relations: set[str] | None = None,
    max_nodes: int = 400,
) -> tuple[nx.Graph, list[str]]:
    """Resolve a friendly-word query to a bounded subgraph for 3D rendering.

    Returns ``(subgraph, seed_node_ids)``. ``relations`` (explicit or inferred
    from the question) narrows traversal to a predicate group. The subgraph
    preserves all original node/edge attributes so it renders identically to a
    slice of the full graph.
    """
    terms = _query_terms(question)
    seeds = _pick_seeds(_score_nodes(G, terms))
    if not seeds:
        return G.__class__(), []
    rel_explicit = relations is not None
    rel_set = relations if rel_explicit else terminology.relations_in_query(question)
    traversal = _filter_graph_by_relations(G, rel_set) if rel_set else G
    nodes, _edges = _bfs(traversal, seeds, depth)
    # Auto-inferred relation filters degrade gracefully: if a predicate word in
    # the question isolates the seeds (no expansion), fall back to the unfiltered
    # graph so the rendered cube is never a lone point. Explicit caller-supplied
    # relations are always honored.
    if rel_set and not rel_explicit and len(nodes) <= len(set(seeds)):
        nodes, _edges = _bfs(G, seeds, depth)
    if len(nodes) > max_nodes:
        # Deterministic cap: always keep the seeds, then highest-degree nodes.
        keep = set(seeds)
        ranked = sorted((n for n in nodes if n not in keep), key=lambda n: (-G.degree(n), n))
        for n in ranked:
            if len(keep) >= max_nodes:
                break
            keep.add(n)
        nodes = keep
    return G.subgraph(nodes).copy(), seeds


def _find_node(G: nx.Graph, label: str) -> list[str]:
    """Return node IDs whose label or ID matches the search term (diacritic-insensitive).

    Results are ordered by three-tier precedence: exact match, then prefix match,
    then substring match. Node-ID exact matches are grouped with label exact matches.
    """
    term = " ".join(_search_tokens(label))
    if not term:
        return []
    exact: list[str] = []
    prefix: list[str] = []
    substring: list[str] = []
    for nid, d in G.nodes(data=True):
        norm_label = d.get("norm_label") or _strip_diacritics(d.get("label") or "").lower()
        bare_label = norm_label.rstrip("()")
        nid_lower = nid.lower()
        if term == norm_label or term == bare_label or term == nid_lower:
            exact.append(nid)
        elif norm_label.startswith(term) or bare_label.startswith(term) or nid_lower.startswith(term):
            prefix.append(nid)
        elif term in norm_label:
            substring.append(nid)
    return exact + prefix + substring


def _run_graph3d_update(path: str) -> dict:
    """Re-run AST-only extraction for ``path`` and report a real outcome.

    Backs the ``graph3d_update`` MCP tool (and is reused by the SDK's CLI
    dispatch path indirectly through the CLI's own ``update`` command). Never
    calls an LLM or external service - mirrors the CLI ``graph3d update``
    rebuild, but never blocks on another process's rebuild lock, so a
    concurrent update is reported as skipped rather than hanging the MCP
    server (see watch._rebuild_lock).
    """
    import contextlib

    from graph3d.watch import _rebuild_code

    watch_path = Path(path)
    if not watch_path.exists():
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "message": f"path not found: {watch_path}",
        }
    # _rebuild_code prints its own progress/diagnostic lines straight to
    # stdout. An MCP stdio server's stdout is reserved exclusively for
    # JSON-RPC protocol messages, so those lines must be redirected (not
    # left to corrupt the transport) rather than reaching the real stdout.
    with contextlib.redirect_stdout(sys.stderr):
        ok = _rebuild_code(watch_path, block_on_lock=False)
    message = (
        "Code graph updated."
        if ok
        else "Update skipped: a rebuild is already in progress, or the rebuild failed - see server logs."
    )
    return {"schema_version": SCHEMA_VERSION, "ok": ok, "message": message}


def _run_graph3d_validate(graph_path: str) -> dict:
    """Validate the on-disk graph export at ``graph_path`` against the real schema.

    Re-reads the raw JSON file rather than reusing an already-loaded
    ``nx.Graph``, because ``json_graph.node_link_graph`` silently drops the
    top-level ``graph3d_schema``/``graph3d_metadata`` keys that
    ``validate_graph_export`` needs in order to check anything beyond
    "is this an nx.Graph" (the previous, always-true tautology this replaces).
    """
    from graph3d.validate import validate_graph_export

    gp = Path(graph_path)
    try:
        raw_text = gp.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "nodes": 0,
            "edges": 0,
            "errors": [f"could not read graph file {gp}: {exc}"],
        }
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "nodes": 0,
            "edges": 0,
            "errors": [f"invalid JSON in {gp}: {exc}"],
        }
    errors = validate_graph_export(data)
    nodes = data.get("nodes", []) if isinstance(data, dict) else []
    links = (data.get("links") if "links" in data else data.get("edges", [])) if isinstance(data, dict) else []
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": not errors,
        "nodes": len(nodes) if isinstance(nodes, list) else 0,
        "edges": len(links) if isinstance(links, list) else 0,
        "errors": errors,
    }


def _filter_blank_stdin() -> None:
    """Filter blank lines from stdin before MCP reads it.

    Some MCP clients (Claude Desktop, etc.) send blank lines between JSON
    messages. The MCP stdio transport tries to parse every line as a
    JSONRPCMessage, so a bare newline triggers a Pydantic ValidationError.
    This installs an OS-level pipe that relays stdin while dropping blanks.
    """
    import os
    import threading

    r_fd, w_fd = os.pipe()
    saved_fd = os.dup(sys.stdin.fileno())

    def _relay() -> None:
        try:
            with open(saved_fd, "rb") as src, open(w_fd, "wb") as dst:
                for line in src:
                    if line.strip():
                        dst.write(line)
                        dst.flush()
        except Exception:
            pass

    threading.Thread(target=_relay, daemon=True).start()
    os.dup2(r_fd, sys.stdin.fileno())
    os.close(r_fd)
    sys.stdin = open(0, "r", closefd=False)


def serve(graph_path: str = "graph3d-out/graph.json") -> None:
    """Start the MCP server. Requires pip install mcp."""
    import threading

    try:
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
        from mcp import types
        from mcp.types import AnyUrl
        from mcp.shared.exceptions import McpError
    except ImportError as e:
        raise ImportError('mcp not installed. Run: pip install "graph3d[mcp]"') from e

    if not _is_graph3d_out_graph(graph_path):
        print(
            "error: MCP server only accepts graph paths inside graph3d-out/graph.json",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        G = _load_graph(graph_path)
    except GraphLoadError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    communities = _communities_from_graph(G)

    # Hot-reload state: mtime+size key lets us detect graph.json changes without
    # polling. Initialised from the file stat at startup so the first tool call
    # never triggers a redundant reload.
    _reload_lock = threading.Lock()
    try:
        _s = Path(graph_path).stat()
        _reload_state: dict = {"mtime_ns": _s.st_mtime_ns, "size": _s.st_size}
    except FileNotFoundError:
        _reload_state = {"mtime_ns": 0, "size": -1}

    def _maybe_reload() -> None:
        nonlocal G, communities
        try:
            s = Path(graph_path).stat()
            key = (s.st_mtime_ns, s.st_size)
        except FileNotFoundError:
            return
        if key == (_reload_state["mtime_ns"], _reload_state["size"]):
            return
        with _reload_lock:
            try:
                s = Path(graph_path).stat()
                key = (s.st_mtime_ns, s.st_size)
            except FileNotFoundError:
                return
            if key == (_reload_state["mtime_ns"], _reload_state["size"]):
                return  # another thread already reloaded
            try:
                new_G = _load_graph(graph_path)
            except GraphLoadError:
                return  # keep serving stale graph on transient read error
            G = new_G
            communities = _communities_from_graph(new_G)
            _reload_state["mtime_ns"], _reload_state["size"] = key

    server = Server("graph3d")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        legacy_tools = [
            types.Tool(
                name="query_graph",
                description="Search the knowledge graph using BFS or DFS. Returns relevant nodes and edges as text context.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "Natural language question or keyword search"},
                        "mode": {"type": "string", "enum": ["bfs", "dfs"], "default": "bfs",
                                 "description": "bfs=broad context, dfs=trace a specific path"},
                        "depth": {"type": "integer", "default": 3, "description": "Traversal depth (1-6)"},
                        "token_budget": {"type": "integer", "default": 2000, "description": "Max output tokens"},
                        "context_filter": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional explicit edge-context filter, e.g. ['call', 'field']",
                        },
                    },
                    "required": ["question"],
                },
            ),
            types.Tool(
                name="get_node",
                description="Get full details for a specific node by label or ID.",
                inputSchema={
                    "type": "object",
                    "properties": {"label": {"type": "string", "description": "Node label or ID to look up"}},
                    "required": ["label"],
                },
            ),
            types.Tool(
                name="get_neighbors",
                description="Get all direct neighbors of a node with edge details.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "relation_filter": {"type": "string", "description": "Optional: filter by relation type"},
                    },
                    "required": ["label"],
                },
            ),
            types.Tool(
                name="get_community",
                description="Get all nodes in a community by community ID.",
                inputSchema={
                    "type": "object",
                    "properties": {"community_id": {"type": "integer", "description": "Community ID (0-indexed by size)"}},
                    "required": ["community_id"],
                },
            ),
            types.Tool(
                name="god_nodes",
                description="Return the most connected nodes - the core abstractions of the knowledge graph.",
                inputSchema={"type": "object", "properties": {"top_n": {"type": "integer", "default": 10}}},
            ),
            types.Tool(
                name="graph_stats",
                description="Return summary statistics: node count, edge count, communities, confidence breakdown.",
                inputSchema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="shortest_path",
                description="Find the shortest path between two concepts in the knowledge graph.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "source": {"type": "string", "description": "Source concept label or keyword"},
                        "target": {"type": "string", "description": "Target concept label or keyword"},
                        "max_hops": {"type": "integer", "default": 8, "description": "Maximum hops to consider"},
                    },
                    "required": ["source", "target"],
                },
            ),
            types.Tool(
                name="render_cube",
                description=(
                    "Render a 3D bitdot cube for a query: resolves the question to a subgraph "
                    "(optionally narrowed by a friendly relation word like 'dataflow', 'schema', "
                    "'inheritance'), writes bitdot-cube.html, and returns the path plus a "
                    "graph3d.viewstate/1 payload so a human can open the exact 3D view you used."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "Question / keyword to center the cube on"},
                        "label": {"type": "string", "description": "Alternative to question: a node label"},
                        "depth": {"type": "integer", "default": 2, "description": "Neighborhood depth (1-4)"},
                        "relation_filter": {
                            "type": "string",
                            "description": "Friendly umbrella word: dataflow|call|import|containment|reference|schema|hierarchy|rationale",
                        },
                        "output_path": {"type": "string", "description": "Optional output HTML path"},
                    },
                },
            ),
            types.Tool(
                name="list_prs",
                description=(
                    "List open GitHub PRs with CI status, review state, and graph impact "
                    "(which communities each PR touches, blast radius). Use this before starting "
                    "work to check if a PR already covers the area you're about to change."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "base": {"type": "string", "description": "Base branch to filter PRs by (auto-detected if omitted)"},
                        "repo": {"type": "string", "description": "GitHub repo (owner/repo). Defaults to current repo."},
                    },
                },
            ),
            types.Tool(
                name="get_pr_impact",
                description=(
                    "Get detailed graph impact for a specific PR: which files it changes, "
                    "which knowledge-graph communities are affected, and how many nodes are touched. "
                    "Use this to assess merge risk or check for overlap with your current work."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "pr_number": {"type": "integer", "description": "PR number to analyse"},
                        "repo": {"type": "string", "description": "GitHub repo (owner/repo). Defaults to current repo."},
                    },
                    "required": ["pr_number"],
                },
            ),
            types.Tool(
                name="triage_prs",
                description=(
                    "Return all actionable open PRs (correct base, not stale) with full graph impact data "
                    "so you can reason about review priority, merge order, and conflict risk. "
                    "Call this when the user asks 'what PRs should I review?' or 'what's ready to merge?'"
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "base": {"type": "string", "description": "Base branch to filter PRs by (auto-detected if omitted)"},
                        "repo": {"type": "string", "description": "GitHub repo (owner/repo). Defaults to current repo."},
                    },
                },
            ),
        ]
        required_tools = [
            types.Tool(
                name=tool.name,
                description=tool.description,
                inputSchema=tool.input_schema,
            )
            for tool in REQUIRED_TOOLS
        ]
        return legacy_tools + required_tools

    def _tool_query_graph(arguments: dict) -> str:
        question = arguments["question"]
        mode = arguments.get("mode", "bfs")
        depth = min(int(arguments.get("depth", 3)), 6)
        budget = int(arguments.get("token_budget", 2000))
        context_filter = arguments.get("context_filter")
        return _query_graph_text(
            G,
            question,
            mode=mode,
            depth=depth,
            token_budget=budget,
            context_filters=context_filter,
        )

    def _tool_get_node(arguments: dict) -> str:
        label = arguments["label"].lower()
        matches = [(nid, d) for nid, d in G.nodes(data=True)
                   if label in (d.get("label") or "").lower() or label == nid.lower()]
        if not matches:
            return f"No node matching '{label}' found."
        nid, d = matches[0]
        # Sanitise every LLM-derived field before concatenation (F-010).
        return "\n".join([
            f"Node: {sanitize_label(d.get('label', nid))}",
            f"  ID: {sanitize_label(nid)}",
            f"  Source: {sanitize_label(str(d.get('source_file', '')))} {sanitize_label(str(d.get('source_location', '')))}",
            f"  Type: {sanitize_label(str(d.get('file_type', '')))}",
            f"  Community: {sanitize_label(str(d.get('community', '')))}",
            f"  Degree: {G.degree(nid)}",
        ])

    def _tool_get_neighbors(arguments: dict) -> str:
        label = arguments["label"].lower()
        rel_filter = arguments.get("relation_filter", "").lower()
        rel_set = terminology.resolve_relations(rel_filter) if rel_filter else set()

        def _rel_match(rel: str) -> bool:
            if not rel_filter:
                return True
            if rel_set:  # friendly umbrella word -> exact relation-set membership
                return rel.lower() in rel_set
            return rel_filter in rel.lower()  # literal/substring fallback

        matches = _find_node(G, label)
        if not matches:
            return f"No node matching '{label}' found."
        nid = matches[0]
        lines = [f"Neighbors of {sanitize_label(G.nodes[nid].get('label', nid))}:"]
        for nb in G.successors(nid):
            d = edge_data(G, nid, nb)
            rel = d.get("relation", "")
            if not _rel_match(rel):
                continue
            lines.append(
                f"  --> {sanitize_label(G.nodes[nb].get('label', nb))} "
                f"[{sanitize_label(str(rel))}] [{sanitize_label(str(d.get('confidence', '')))}]"
            )
        for nb in G.predecessors(nid):
            d = edge_data(G, nb, nid)
            rel = d.get("relation", "")
            if not _rel_match(rel):
                continue
            lines.append(
                f"  <-- {sanitize_label(G.nodes[nb].get('label', nb))} "
                f"[{sanitize_label(str(rel))}] [{sanitize_label(str(d.get('confidence', '')))}]"
            )
        return "\n".join(lines)

    def _tool_get_community(arguments: dict) -> str:
        cid = int(arguments["community_id"])
        nodes = communities.get(cid, [])
        if not nodes:
            return f"Community {cid} not found."
        lines = [f"Community {cid} ({len(nodes)} nodes):"]
        for n in nodes:
            d = G.nodes[n]
            # Sanitise label and source_file (F-010).
            lines.append(
                f"  {sanitize_label(d.get('label', n))} "
                f"[{sanitize_label(str(d.get('source_file', '')))}]"
            )
        return "\n".join(lines)

    def _tool_god_nodes(arguments: dict) -> str:
        from graph3d.analyze import god_nodes as _god_nodes
        nodes = _god_nodes(G, top_n=int(arguments.get("top_n", 10)))
        lines = ["God nodes (most connected):"]
        lines += [f"  {i}. {n['label']} - {n['degree']} edges" for i, n in enumerate(nodes, 1)]
        return "\n".join(lines)

    def _tool_graph_stats(_: dict) -> str:
        confs = [d.get("confidence", "EXTRACTED") for _, _, d in G.edges(data=True)]
        total = len(confs) or 1
        return (
            f"Nodes: {G.number_of_nodes()}\n"
            f"Edges: {G.number_of_edges()}\n"
            f"Communities: {len(communities)}\n"
            f"EXTRACTED: {round(confs.count('EXTRACTED')/total*100)}%\n"
            f"INFERRED: {round(confs.count('INFERRED')/total*100)}%\n"
            f"AMBIGUOUS: {round(confs.count('AMBIGUOUS')/total*100)}%\n"
        )

    def _tool_shortest_path(arguments: dict) -> str:
        src_scored = _score_nodes(G, [t.lower() for t in arguments["source"].split()])
        tgt_scored = _score_nodes(G, [t.lower() for t in arguments["target"].split()])
        if not src_scored:
            return f"No node matching source '{arguments['source']}' found."
        if not tgt_scored:
            return f"No node matching target '{arguments['target']}' found."
        src_nid, tgt_nid = src_scored[0][1], tgt_scored[0][1]
        # Ambiguity guard: when both queries resolve to the same node, the
        # shortest path is trivially zero hops, which is almost never what the
        # caller wanted (see bug #828).
        if src_nid == tgt_nid:
            return (
                f"'{arguments['source']}' and '{arguments['target']}' both resolved to "
                f"the same node '{src_nid}'. Use a more specific label or the exact node ID."
            )
        warnings: list[str] = []
        for name, scored in (("source", src_scored), ("target", tgt_scored)):
            if len(scored) >= 2:
                top, runner = scored[0][0], scored[1][0]
                if top > 0 and (top - runner) / top < 0.10:
                    warnings.append(
                        f"warning: {name} match was ambiguous "
                        f"(top score {top:g}, runner-up {runner:g})"
                    )
        max_hops = int(arguments.get("max_hops", 8))
        try:
            # Use undirected view for path-finding (works regardless of query src/tgt order)
            path_nodes = nx.shortest_path(G.to_undirected(as_view=True), src_nid, tgt_nid)
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return f"No path found between '{G.nodes[src_nid].get('label', src_nid)}' and '{G.nodes[tgt_nid].get('label', tgt_nid)}'."
        hops = len(path_nodes) - 1
        if hops > max_hops:
            return f"Path exceeds max_hops={max_hops} ({hops} hops found)."
        segments = []
        for i in range(len(path_nodes) - 1):
            u, v = path_nodes[i], path_nodes[i + 1]
            if G.has_edge(u, v):
                edata = edge_data(G, u, v)
                forward = True
            else:
                edata = edge_data(G, v, u)
                forward = False
            rel = edata.get("relation", "")
            conf = edata.get("confidence", "")
            conf_str = f" [{conf}]" if conf else ""
            if i == 0:
                segments.append(G.nodes[u].get("label", u))
            if forward:
                segments.append(f"--{rel}{conf_str}--> {G.nodes[v].get('label', v)}")
            else:
                segments.append(f"<--{rel}{conf_str}-- {G.nodes[v].get('label', v)}")
        prefix = ("\n".join(warnings) + "\n") if warnings else ""
        return prefix + f"Shortest path ({hops} hops):\n  " + " ".join(segments)

    def _tool_graph3d_affected(arguments: dict) -> str:
        query = str(arguments.get("query", ""))
        depth = int(arguments.get("depth", 2))
        relations = tuple(arguments.get("relations", ()))
        if not query:
            return "No query provided."
        if relations:
            return format_affected(G, query, depth=depth, relations=relations)
        return format_affected(G, query, depth=depth)

    def _tool_graph3d_update(arguments: dict) -> str:
        path = str(arguments.get("path", "."))
        return json.dumps(_run_graph3d_update(path))

    def _tool_graph3d_validate(_: dict) -> str:
        return json.dumps(_run_graph3d_validate(graph_path))

    def _tool_graph3d_export(arguments: dict) -> str:
        export_format = str(arguments.get("format", "report")).lower()
        if export_format == "stats":
            return _tool_graph_stats({})
        report_path = Path(graph_path).parent / "GRAPH_REPORT.md"
        if report_path.exists():
            return report_path.read_text(encoding="utf-8")
        return "GRAPH_REPORT.md not found."

    def _tool_graph3d_prs(arguments: dict) -> str:
        return _tool_triage_prs(arguments)

    def _tool_list_prs(arguments: dict) -> str:
        from graph3d.prs import fetch_prs, fetch_worktrees, format_prs_text, _detect_default_branch
        repo = arguments.get("repo") or None
        base = arguments.get("base") or _detect_default_branch(repo)
        try:
            prs = fetch_prs(repo=repo, base=base)
        except RuntimeError as e:
            return f"Error: {e}"
        worktrees = fetch_worktrees()
        for pr in prs:
            pr.worktree_path = worktrees.get(pr.branch)
        return format_prs_text(prs, base)

    def _tool_get_pr_impact(arguments: dict) -> str:
        from graph3d.prs import fetch_pr_files, compute_pr_impact, _gh, _parse_ci
        number = int(arguments["pr_number"])
        repo = arguments.get("repo") or None
        # Use gh pr view directly — works for any base branch, not just the default
        view_args = ["pr", "view", str(number), "--json",
                     "title,headRefName,baseRefName,author,isDraft,reviewDecision,statusCheckRollup,updatedAt"]
        if repo:
            view_args += ["--repo", repo]
        pr_data = _gh(*view_args)
        if pr_data is None:
            return f"PR #{number} not found or gh not authenticated."
        files = fetch_pr_files(number, repo)
        if not files:
            return f"PR #{number}: no changed files found (may require gh auth)."
        comms, nodes = compute_pr_impact(files, G)
        ci = _parse_ci(pr_data.get("statusCheckRollup") or [])
        lines = [
            f"PR #{number}: {pr_data['title']}",
            f"CI: {ci}  Review: {pr_data.get('reviewDecision') or 'none'}",
            f"Base: {pr_data['baseRefName']}  Author: {(pr_data.get('author') or {}).get('login', '?')}",
            f"\nGraph impact: {nodes} nodes across {len(comms)} communities",
            f"Communities touched: {comms}",
            f"Files changed ({len(files)}):",
        ]
        lines += [f"  {f}" for f in files[:20]]
        if len(files) > 20:
            lines.append(f"  … and {len(files) - 20} more")
        return "\n".join(lines)

    def _tool_triage_prs(arguments: dict) -> str:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from graph3d.prs import fetch_prs, fetch_worktrees, fetch_pr_files, compute_pr_impact, _STATUS_ORDER, _detect_default_branch
        repo = arguments.get("repo") or None
        base = arguments.get("base") or _detect_default_branch(repo)
        try:
            prs = fetch_prs(repo=repo, base=base)
        except RuntimeError as e:
            return f"Error: {e}"
        worktrees = fetch_worktrees()
        for pr in prs:
            pr.worktree_path = worktrees.get(pr.branch)
        actionable = [p for p in prs if p.base_branch == base and p.status not in ("WRONG-BASE", "STALE")]
        if not actionable:
            return f"No actionable PRs targeting {base}."
        # Fetch diffs concurrently then compute graph impact using in-memory G
        workers = min(8, len(actionable))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_to_pr = {pool.submit(fetch_pr_files, pr.number, repo): pr for pr in actionable}
            for fut in as_completed(future_to_pr):
                pr = future_to_pr[fut]
                try:
                    files = fut.result()
                except Exception:
                    files = []
                if files:
                    pr.files_changed = files
                    pr.communities_touched, pr.nodes_affected = compute_pr_impact(files, G)
        header = (
            f"Actionable PRs targeting {base}: {len(actionable)}\n"
            "Rank these by review priority. Higher blast_radius = more graph communities affected = higher merge risk.\n"
        )
        lines = [header]
        for p in sorted(actionable, key=lambda x: (_STATUS_ORDER.index(x.status) if x.status in _STATUS_ORDER else 99)):
            impact = f"  blast_radius={p.blast_radius}" if p.blast_radius else ""
            wt = f"  worktree={p.worktree_path}" if p.worktree_path else ""
            lines.append(
                f"PR #{p.number} [{p.status}] CI={p.ci_status} review={p.review_decision or 'none'} "
                f"age={p.days_old}d author={p.author}{impact}{wt}\n  title: {p.title}"
            )
        return "\n\n".join(lines)

    def _tool_render_cube(arguments: dict) -> str:
        from graph3d.bitdot_cube import to_bitdot_cube_html

        question = (arguments.get("question") or arguments.get("label") or "").strip()
        if not question:
            return "Provide a 'question' or 'label' to render."
        depth = min(int(arguments.get("depth", 2)), 4)
        rel_arg = arguments.get("relation_filter")
        relations = terminology.resolve_relations(rel_arg) if rel_arg else None
        if relations is not None and not relations:
            relations = None  # unknown umbrella word -> don't over-filter
        H, seeds = build_query_subgraph(G, question, depth=depth, relations=relations)
        if H.number_of_nodes() == 0:
            return f"No nodes matched '{sanitize_label(question)}'."
        sub_comms = _communities_from_graph(H)
        out_dir = Path(graph_path).parent.resolve()
        raw_out = arguments.get("output_path")
        if raw_out:
            # Security: output_path is agent-supplied and graph3d reasons over
            # untrusted ingested content, so confine writes to the graph output
            # directory. Take the basename only (strips directories and drive),
            # force an .html suffix, and re-check containment to reject any
            # absolute path or parent-directory escape.
            name = Path(str(raw_out)).name
            if not name:
                return "Invalid output_path: provide a file name."
            if not name.lower().endswith(".html"):
                name += ".html"
            candidate = (out_dir / name).resolve()
            try:
                candidate.relative_to(out_dir)
            except ValueError:
                return "output_path must stay within the graph output directory."
            out_path = str(candidate)
        else:
            out_path = str(out_dir / "bitdot-cube.html")
        try:
            to_bitdot_cube_html(H, sub_comms, out_path, node_limit=max(5000, H.number_of_nodes() + 1))
        except Exception as exc:
            return f"Could not render bitdot cube: {exc}"
        focus = seeds[0] if seeds else None
        focus_label = G.nodes[focus].get("label", focus) if (focus and focus in G) else "-"
        view_state = make_view_state(focus=focus, focus_depth=depth)
        return "\n".join([
            f"bitdot cube rendered: {sanitize_label(out_path)}",
            f"  nodes: {H.number_of_nodes()}  links: {H.number_of_edges()}  clusters: {len(sub_comms)}",
            f"  focus: {sanitize_label(str(focus_label))}",
            "  view_state (graph3d.viewstate/1):",
            json.dumps(view_state),
        ])

    _handlers = {
        "query_graph": _tool_query_graph,
        "get_node": _tool_get_node,
        "get_neighbors": _tool_get_neighbors,
        "get_community": _tool_get_community,
        "god_nodes": _tool_god_nodes,
        "graph_stats": _tool_graph_stats,
        "shortest_path": _tool_shortest_path,
        "render_cube": _tool_render_cube,
        "list_prs": _tool_list_prs,
        "get_pr_impact": _tool_get_pr_impact,
        "triage_prs": _tool_triage_prs,
        "graph3d_query": _tool_query_graph,
        "graph3d_explain": lambda arguments: _tool_get_node({"label": arguments.get("concept", "")}),
        "graph3d_path": _tool_shortest_path,
        "graph3d_affected": _tool_graph3d_affected,
        "graph3d_update": _tool_graph3d_update,
        "graph3d_validate": _tool_graph3d_validate,
        "graph3d_export": _tool_graph3d_export,
        "graph3d_prs": _tool_graph3d_prs,
    }

    def _load_community_labels() -> dict[int, str]:
        labels_path = Path(graph_path).parent / ".graph3d_labels.json"
        if labels_path.exists():
            try:
                return {int(k): v for k, v in json.loads(labels_path.read_text(encoding="utf-8")).items()}
            except Exception:
                pass
        return {cid: f"Community {cid}" for cid in communities}

    # --- Prompts: REQUIRED_PROMPTS catalog wired to real list_prompts/get_prompt
    # protocol handlers. Previously the catalog was only ever read by
    # graph://schema and the static contract-catalog unit test
    # (test_platform_contracts.py); no runtime handler was registered for
    # ListPromptsRequest/GetPromptRequest, so a real MCP client calling
    # session.list_prompts() received McpError METHOD_NOT_FOUND from the SDK's
    # own dispatcher (mcp.server.lowlevel.server.Server._handle_request's
    # `else` branch - no handler in self.request_handlers for that request
    # type). Each prompt body below is grounded in the live G/communities state
    # via the same _tool_* helpers the tools above use (so _maybe_reload() keeps
    # prompt content current too) rather than static boilerplate text.
    def _prompt_architecture_review(arguments: dict) -> str:
        focus = str(arguments.get("focus") or "").strip()
        labels = _load_community_labels()
        comm_lines = [
            f"- {labels.get(cid, f'Community {cid}')} ({len(nodes)} nodes)"
            for cid, nodes in sorted(communities.items(), key=lambda kv: -len(kv[1]))[:15]
        ]
        sections = [
            "Review the architecture of this codebase using the grounded graph context "
            "below. Identify major subsystems, their responsibilities, and how they "
            "interact; flag any concentration of responsibility (god nodes) or weakly "
            "connected areas as risks.",
            "## Graph summary\n" + _tool_graph_stats({}),
            "## Top communities\n" + ("\n".join(comm_lines) if comm_lines else "(no communities detected)"),
            "## Most-connected nodes\n" + _tool_god_nodes({"top_n": 10}),
        ]
        if focus:
            sections.append(f"## Focus: {focus}\n" + _tool_get_node({"label": focus}))
        return "\n\n".join(sections)

    def _prompt_implementation_map(arguments: dict) -> str:
        concept = str(arguments.get("concept") or "").strip()
        if not concept:
            raise McpError(types.ErrorData(
                code=types.INVALID_PARAMS,
                message="implementation_map requires a non-empty 'concept' argument.",
            ))
        return "\n\n".join([
            f"Map where the implementation concern '{concept}' lives using the graph "
            "artifacts below. If no matching node was found, say so explicitly rather "
            "than guessing a location.",
            "## Node detail\n" + _tool_get_node({"label": concept}),
            "## Direct neighbors\n" + _tool_get_neighbors({"label": concept}),
        ])

    def _prompt_risk_review(arguments: dict) -> str:
        concept = str(arguments.get("concept") or "").strip()
        if not concept:
            raise McpError(types.ErrorData(
                code=types.INVALID_PARAMS,
                message="risk_review requires a non-empty 'concept' argument.",
            ))
        try:
            depth = int(arguments.get("depth", 2))
        except (TypeError, ValueError):
            depth = 2
        return "\n\n".join([
            f"Assess the merge/change risk of modifying '{concept}' using the affected "
            "graph neighborhood below. Call out blast radius, cross-community impact, "
            "and anything that could not be resolved in the graph.",
            "## Affected neighborhood\n" + _tool_graph3d_affected({"query": concept, "depth": depth}),
        ])

    def _prompt_test_plan_from_graph(arguments: dict) -> str:
        concept = str(arguments.get("concept") or "").strip()
        if not concept:
            raise McpError(types.ErrorData(
                code=types.INVALID_PARAMS,
                message="test_plan_from_graph requires a non-empty 'concept' argument.",
            ))
        try:
            depth = int(arguments.get("depth", 2))
        except (TypeError, ValueError):
            depth = 2
        return "\n\n".join([
            f"Generate a test plan for changes to '{concept}' covering the affected graph "
            "regions below. Propose concrete test cases per affected node/relation; "
            "explicitly note any region that could not be resolved in the graph rather "
            "than inventing tests for it.",
            "## Affected regions\n" + _tool_graph3d_affected({"query": concept, "depth": depth}),
        ])

    _prompt_builders = {
        "architecture_review": _prompt_architecture_review,
        "implementation_map": _prompt_implementation_map,
        "risk_review": _prompt_risk_review,
        "test_plan_from_graph": _prompt_test_plan_from_graph,
    }
    _prompt_arguments: dict[str, list] = {
        "architecture_review": [
            types.PromptArgument(
                name="focus",
                description="Optional node label/keyword to additionally zoom in on.",
                required=False,
            ),
        ],
        "implementation_map": [
            types.PromptArgument(
                name="concept",
                description="Implementation concern to map (node label or keyword).",
                required=True,
            ),
        ],
        "risk_review": [
            types.PromptArgument(
                name="concept",
                description="Changed concept/area to assess merge risk for.",
                required=True,
            ),
            types.PromptArgument(
                name="depth",
                description="Neighborhood depth to consider (default 2).",
                required=False,
            ),
        ],
        "test_plan_from_graph": [
            types.PromptArgument(
                name="concept",
                description="Changed/implemented area that needs test coverage.",
                required=True,
            ),
            types.PromptArgument(
                name="depth",
                description="Neighborhood depth to consider (default 2).",
                required=False,
            ),
        ],
    }

    @server.list_prompts()
    async def list_prompts() -> list[types.Prompt]:
        return [
            types.Prompt(
                name=prompt.name,
                description=prompt.description,
                arguments=_prompt_arguments.get(prompt.name, []),
            )
            for prompt in REQUIRED_PROMPTS
        ]

    @server.get_prompt()
    async def get_prompt(name: str, arguments: dict[str, str] | None) -> types.GetPromptResult:
        _maybe_reload()
        builder = _prompt_builders.get(name)
        if builder is None:
            raise McpError(types.ErrorData(
                code=types.INVALID_PARAMS,
                message=f"Unknown prompt: {name!r}. Available prompts: {sorted(_prompt_builders)}",
            ))
        description = next(p.description for p in REQUIRED_PROMPTS if p.name == name)
        text = builder(arguments or {})
        return types.GetPromptResult(
            description=description,
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text=text),
                )
            ],
        )

    @server.list_resources()
    async def list_resources() -> list[types.Resource]:
        resources = [
            types.Resource(uri=AnyUrl("graph3d://report"), name="Graph Report", description="Full GRAPH_REPORT.md", mimeType="text/markdown"),
            types.Resource(uri=AnyUrl("graph3d://stats"), name="Graph Stats", description="Node/edge/community counts and confidence breakdown", mimeType="text/plain"),
            types.Resource(uri=AnyUrl("graph3d://god-nodes"), name="God Nodes", description="Top 10 most-connected nodes", mimeType="text/plain"),
            types.Resource(uri=AnyUrl("graph3d://surprises"), name="Surprising Connections", description="Cross-community surprising connections", mimeType="text/plain"),
            types.Resource(uri=AnyUrl("graph3d://audit"), name="Confidence Audit", description="EXTRACTED/INFERRED/AMBIGUOUS edge breakdown", mimeType="text/plain"),
            types.Resource(uri=AnyUrl("graph3d://questions"), name="Suggested Questions", description="Suggested questions for this codebase", mimeType="text/plain"),
        ]
        resources.extend(
            types.Resource(
                uri=AnyUrl(resource.uri.replace("{id}", "id").replace("{source}", "source").replace("{target}", "target")),
                name=resource.name,
                description=resource.description,
                mimeType=resource.mime_type,
            )
            for resource in REQUIRED_RESOURCES
        )
        return resources

    @server.read_resource()
    async def read_resource(uri: AnyUrl) -> str:
        _maybe_reload()
        uri_str = str(uri)
        if uri_str == "graph3d://report":
            report_path = Path(graph_path).parent / "GRAPH_REPORT.md"
            if report_path.exists():
                return report_path.read_text(encoding="utf-8")
            return "GRAPH_REPORT.md not found. Run graph3d extract first."
        if uri_str == "graph3d://stats":
            return _tool_graph_stats({})
        if uri_str == "graph3d://god-nodes":
            return _tool_god_nodes({"top_n": 10})
        if uri_str == "graph3d://surprises":
            try:
                from graph3d.analyze import surprising_connections
                surprises = surprising_connections(G, communities, top_n=10)
                if not surprises:
                    return "No surprising connections found."
                lines = ["Surprising cross-community connections:"]
                for s in surprises:
                    lines.append(f"  {s.get('source', '')} <-> {s.get('target', '')} [{s.get('relation', '')}]")
                return "\n".join(lines)
            except Exception as exc:
                return f"Could not compute surprising connections: {exc}"
        if uri_str == "graph3d://audit":
            confs = [d.get("confidence", "EXTRACTED") for _, _, d in G.edges(data=True)]
            total = len(confs) or 1
            return (
                f"Total edges: {total}\n"
                f"EXTRACTED: {confs.count('EXTRACTED')} ({round(confs.count('EXTRACTED')/total*100)}%)\n"
                f"INFERRED: {confs.count('INFERRED')} ({round(confs.count('INFERRED')/total*100)}%)\n"
                f"AMBIGUOUS: {confs.count('AMBIGUOUS')} ({round(confs.count('AMBIGUOUS')/total*100)}%)\n"
            )
        if uri_str == "graph3d://questions":
            try:
                from graph3d.analyze import suggest_questions
                community_labels = _load_community_labels()
                questions = suggest_questions(G, communities, community_labels, top_n=10)
                if not questions:
                    return "No suggested questions available."
                lines = ["Suggested questions:"]
                for q in questions:
                    if isinstance(q, dict):
                        lines.append(f"  - {q.get('question', '')}")
                    else:
                        lines.append(f"  - {q}")
                return "\n".join(lines)
            except Exception as exc:
                return f"Could not generate questions: {exc}"
        if uri_str == "graph://summary":
            return _tool_graph_stats({})
        if uri_str == "graph://report":
            report_path = Path(graph_path).parent / "GRAPH_REPORT.md"
            if report_path.exists():
                return report_path.read_text(encoding="utf-8")
            return "GRAPH_REPORT.md not found. Run graph3d extract first."
        if uri_str == "graph://communities":
            lines = [f"Communities: {len(communities)}"]
            for community_id, nodes in communities.items():
                lines.append(f"- {community_id}: {len(nodes)} nodes")
            return "\n".join(lines)
        if uri_str == "graph://schema":
            return json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "resources": [resource.__dict__ for resource in REQUIRED_RESOURCES],
                    "tools": [tool.__dict__ for tool in REQUIRED_TOOLS],
                    "prompts": [prompt.__dict__ for prompt in REQUIRED_PROMPTS],
                },
                indent=2,
            )
        if uri_str.startswith("graph://nodes/"):
            node_id = uri_str.split("graph://nodes/", 1)[1]
            return _tool_get_node({"label": node_id})
        if uri_str.startswith("graph://paths/"):
            _, payload = uri_str.split("graph://paths/", 1)
            source, target = payload.split("/", 1)
            return _tool_shortest_path({"source": source, "target": target})
        raise ValueError(f"Unknown resource: {uri_str}")

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        _maybe_reload()
        handler = _handlers.get(name)
        if not handler:
            return [
                types.TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "unknown_tool", "message": f"Unknown tool: {name}"},
                            "schema_version": SCHEMA_VERSION,
                        }
                    ),
                )
            ]
        try:
            return [types.TextContent(type="text", text=handler(arguments))]
        except Exception as exc:
            return [
                types.TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "tool_execution_error", "message": str(exc)},
                            "tool": name,
                            "schema_version": SCHEMA_VERSION,
                        }
                    ),
                )
            ]

    import asyncio

    async def main() -> None:
        async with stdio_server() as streams:
            await server.run(streams[0], streams[1], server.create_initialization_options())

    _filter_blank_stdin()
    asyncio.run(main())


if __name__ == "__main__":
    graph_path = sys.argv[1] if len(sys.argv) > 1 else "graph3d-out/graph.json"
    serve(graph_path)
