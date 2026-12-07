"""Shape semantic object model: polycube shape classes, shape path patterns, and Plinko outcome cups.

Python port of 3DKG ``src/shapes.js`` and the browser ``shape_som.js``. All three are driven by the
shared ``shape-library/v1`` document (bundled as ``graph3d/schemas/shape-library.v1.json``) and must
produce identical ids, classifications, path signatures, and Plinko walks for the same input.

Identifier scheme:
    shp.<class>                 shape class                 shp.python.3_14
    frm.<class>.<polycube>.<n>  polycube form               frm.heybuddy.X5.0
    obj.<class>.<nnn>           bound object (per class)    obj.python.003
    spp.<hex8>                  shape path pattern          FNV-1a of the class signature
    cup.<id>                    outcome cup                 cup.github
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from graph3d.security import sanitize_label, sanitize_metadata

MODEL_SCHEMA = "shape-som/v1"
LIBRARY_SCHEMA = "shape-library/v1"
DEFAULT_BUCKETS = 48
DEFAULT_MAX_STEPS = 32
LIBRARY_PATH = Path(__file__).parent / "schemas" / "shape-library.v1.json"

_M32 = 0xFFFFFFFF


# ---------------------------------------------------------------------------
# Deterministic hashing / rng (bit-exact with shape_som.js)
# ---------------------------------------------------------------------------
def hash32(text: Any) -> int:
    """FNV-1a over UTF-16 code units, matching JS ``charCodeAt``."""
    h = 2166136261
    data = str(text).encode("utf-16-le", "surrogatepass")
    for i in range(0, len(data), 2):
        h ^= data[i] | (data[i + 1] << 8)
        h = (h * 16777619) & _M32
    return h


def rng32(seed: int):
    """mulberry32 generator returning floats in [0, 1)."""
    state = seed & _M32

    def _next() -> float:
        nonlocal state
        state = (state + 0x6D2B79F5) & _M32
        t = ((state ^ (state >> 15)) * (1 | state)) & _M32
        t = ((t + (((t ^ (t >> 7)) * (61 | t)) & _M32)) & _M32) ^ t
        return ((t ^ (t >> 14)) & _M32) / 4294967296

    return _next


def _hex8(n: int) -> str:
    return format(n & _M32, "08x")


def _pad3(n: int) -> str:
    return str(n).zfill(3)


def _round6(x: float) -> float:
    return math.floor(x * 1e6 + 0.5) / 1e6


def _to_epoch(value: Any) -> float | int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ms = parsed.timestamp() * 1000
    return int(ms) if ms == int(ms) else ms


def load_library(path: str | Path | None = None) -> dict:
    """Load a shape-library/v1 document (bundled copy by default)."""
    target = Path(path) if path else LIBRARY_PATH
    library = json.loads(target.read_text(encoding="utf-8"))
    if library.get("schemaVersion") != LIBRARY_SCHEMA:
        raise ValueError(f"expected {LIBRARY_SCHEMA} library, got {library.get('schemaVersion')!r}")
    return library


def _flags(js_flags: str) -> int:
    # JS \b \w \d \s are ASCII-only, so match with re.ASCII.
    return re.ASCII | (re.IGNORECASE if "i" in js_flags else 0)


class ShapeModel:
    """Classifier, binder, path builder, and scorer driven by a shape library."""

    def __init__(self, library: dict | None = None) -> None:
        library = library or load_library()
        if library.get("schemaVersion") != LIBRARY_SCHEMA:
            raise ValueError(f"ShapeModel requires a {LIBRARY_SCHEMA} library")
        self.library = library
        self.classes: dict[str, dict] = {c["id"]: dict(c) for c in library["classes"]}
        self.cups: dict[str, dict] = {c["id"]: c for c in library["outcomes"]["cups"]}
        classifier = library["classifier"]
        self.rules = [(r["shape"], re.compile(r["pattern"], _flags(r["flags"]))) for r in classifier["rules"]]
        py = classifier["python"]
        self.python_regex = re.compile(py["pattern"], _flags(py["flags"]))
        self.greeting_regex = re.compile(classifier["greeting"]["pattern"], _flags(classifier["greeting"]["flags"]))
        self.rows: int = library["plinko"]["rows"]

    # -- classes -----------------------------------------------------------
    def has_class(self, class_id: str) -> bool:
        return class_id in self.classes

    def ensure_python(self, minor: int) -> str:
        """Resolve (creating on demand) the class for a Python minor version, e.g. python.3_14."""
        class_id = f"python.3_{minor}"
        if class_id not in self.classes:
            py = self.library["classifier"]["python"]
            v = py["versions"].get(str(minor)) or py["fallback"]
            self.classes[class_id] = {
                "id": class_id,
                "shp": f"shp.{class_id}",
                "label": f"Python 3.{minor}",
                "group": "runtime",
                "color": v["color"],
                "polycubes": [v["polycube"]],
                "parent": "python",
                "minor": minor,
                "description": f"Python 3.{minor}" + (" (dark mint green)" if minor == 14 else ""),
            }
        return class_id

    def is_greeting(self, text: Any) -> bool:
        return bool(self.greeting_regex.search(str(text or "")))

    def classify(self, text: Any) -> list[str]:
        """Ordered, de-duplicated class ids matched in free text."""
        s = str(text or "")
        out: list[str] = []

        def add(class_id: str) -> None:
            if class_id not in out:
                out.append(class_id)

        for shape, rx in self.rules:
            if rx.search(s):
                add(shape)
        py = self.library["classifier"]["python"]
        for m in self.python_regex.finditer(s):
            minor = int(m.group(1) or m.group(2))
            if py["minMinor"] <= minor <= py["maxMinor"]:
                add("python")
                add(self.ensure_python(minor))
        return out

    def _resolve_color(self, color: str, theme: str) -> str | None:
        if not color.startswith("-"):
            return color
        token = self.library["colorTokens"].get(color)
        if not token:
            return None
        return token.get("dark" if theme == "dark" else "light") or token.get("light")

    def color_of(self, class_id: str, theme: str = "light") -> str | None:
        cls = self.classes.get(class_id)
        return self._resolve_color(cls["color"], theme) if cls else None

    def cup_color(self, cup_id: str, theme: str = "light") -> str | None:
        cup = self.cups.get(cup_id)
        return self._resolve_color(cup["color"], theme) if cup else None

    # -- forms and objects -------------------------------------------------
    def form_for(self, class_id: str, rank: int) -> dict:
        cls = self.classes[class_id]
        fam = cls["polycubes"]
        name = fam[0] if cls.get("fixed") else fam[rank % len(fam)]
        spec = self.library["polycubes"][name]
        idx = 0 if cls.get("fixed") else (rank // len(fam)) % spec["orientations"]
        return {"polycube": name, "orientation": idx, "frm": f"frm.{class_id}.{name}.{idx}"}

    def cells(self, name: str) -> list[list[int]] | None:
        spec = self.library["polycubes"].get(name)
        return [list(c) for c in spec["cells"]] if spec else None

    def bind(self, items: Iterable[dict], cat_of) -> dict[str, dict]:
        """Bind items to unique obj.* ids ranked per class (sorted by item id)."""
        rank: dict[str, int] = {}
        made: dict[str, dict] = {}
        for item in sorted(items, key=lambda it: it["id"]):
            cat = cat_of(item)
            if not self.has_class(cat):
                continue
            r = rank.get(cat, 0)
            rank[cat] = r + 1
            form = self.form_for(cat, r)
            made[item["id"]] = {
                "oid": f"obj.{cat}.{_pad3(r + 1)}",
                "shp": self.classes[cat]["shp"],
                "frm": form["frm"],
                "cat": cat,
                "node": item["id"],
            }
        return made

    # -- outcomes ----------------------------------------------------------
    def outcome(self, evidence: dict | None) -> str:
        """First matching evidence flag by priority wins."""
        for key in self.library["outcomes"]["priority"]:
            if evidence and evidence.get(key):
                return key
        return self.library["outcomes"]["neutral"]

    def plinko_path(self, session_id: str, cup: str) -> dict:
        """Illustrative walk seeded by the id; exactly ``bin`` right-steps so the ball lands in its cup."""
        n = self.rows
        bins = self.cups[cup]["bins"]
        r = rng32(hash32(session_id))
        landing = bins[math.floor(r() * len(bins))]
        steps = [1 if i < landing else 0 for i in range(n)]
        for k in range(n - 1, 0, -1):
            j = math.floor(r() * (k + 1))
            steps[k], steps[j] = steps[j], steps[k]
        lane = 0
        lanes = [0]
        for s in steps:
            lane += s
            lanes.append(lane)
        return {"bin": landing, "lanes": lanes}

    # -- path of one session -----------------------------------------------
    def path_of(self, session: dict, max_steps: int | None = None) -> dict:
        limit = max_steps or DEFAULT_MAX_STEPS
        cats: list[str] = []
        step_at: list[Any] = []

        def push(cat: str) -> bool:
            if cats and cats[-1] == cat:
                return False
            cats.append(cat)
            return True

        prompt = session.get("prompt")
        opener = prompt if prompt is not None else session.get("label")
        if self.is_greeting(opener):
            push(self.library["classifier"]["greeting"]["shape"])
            step_at.append(None)

        texts: list[tuple[Any, Any]] = []
        if prompt:
            texts.append((prompt, None))
        for event in session.get("events") or []:
            if isinstance(event, str):
                texts.append((event, None))
            elif event:
                texts.append((event.get("text"), _to_epoch(event.get("at"))))

        def record(cat: str, at: Any) -> None:
            if push(cat):
                step_at.append(at)

        for text, at in texts:
            for cat in self.classify(text):
                record(cat, at)
        for cat in session.get("tags") or []:
            if self.has_class(cat):
                record(cat, None)

        if len(cats) > limit:
            del cats[limit:]
            del step_at[limit:]
        hub = cats[0] if cats else "session"
        if not cats:
            cats = [hub]
            step_at = [None]
        signature = ">".join(cats)
        return {
            "hub": hub,
            "cats": cats,
            "at": step_at,
            "signature": signature,
            "pattern": f"spp.{_hex8(hash32(signature))}",
        }

    # -- occurrence --------------------------------------------------------
    def occurrence(self, items: list[dict], nb: int = DEFAULT_BUCKETS) -> dict:
        rows: dict[str, dict] = {}
        co: dict[str, int] = {}
        for item in items:
            b = min(nb - 1, max(0, math.floor(item["t"] * nb)))
            seen: list[str] = []
            for c in item["cats"]:
                if c not in seen:
                    seen.append(c)
            for c in seen:
                row = rows.get(c)
                if row is None:
                    row = rows[c] = {"shp": self.classes[c]["shp"], "counts": [0] * nb, "total": 0, "first": 1, "last": 0}
                row["counts"][b] += 1
                row["total"] += 1
                row["first"] = min(row["first"], item["t"])
                row["last"] = max(row["last"], item["t"])
            for i in range(len(seen)):
                for j in range(i + 1, len(seen)):
                    a, bb = (seen[i], seen[j]) if seen[i] < seen[j] else (seen[j], seen[i])
                    key = f"{a}|{bb}"
                    co[key] = co.get(key, 0) + 1
        row_list = [rows[c] for c in sorted(rows)]
        co_list = []
        for key, count in co.items():
            a, bb = key.split("|")
            co_list.append({"a": self.classes[a]["shp"], "b": self.classes[bb]["shp"], "count": count})
        co_list.sort(key=lambda x: (-x["count"], x["a"], x["b"]))
        return {"buckets": nb, "rows": row_list, "cooccurrence": co_list}

    # -- model -------------------------------------------------------------
    def build_model(self, sessions: list[dict], *, buckets: int | None = None, max_steps: int | None = None) -> dict:
        """Build a shape-som/v1 document. Session: id, label?, start?, t?, prompt?, events?, tags?, evidence?, cup?, why?."""
        nb = buckets or DEFAULT_BUCKETS
        entries = []
        for s in sessions:
            path = self.path_of(s, max_steps)
            declared = s.get("cup")
            cup = declared if declared and declared in self.cups else self.outcome(s.get("evidence"))
            entries.append({"src": s, "start": _to_epoch(s.get("start")), "path": path, "cup": cup})
        entries.sort(key=lambda x: (math.inf if x["start"] is None else x["start"], x["src"]["id"]))
        starts = [x["start"] for x in entries if x["start"] is not None]
        t0 = min(starts) if starts else 0
        t1 = max(starts) if starts else 0
        span = t1 - t0
        for i, x in enumerate(entries):
            given = x["src"].get("t")
            if isinstance(given, (int, float)) and not isinstance(given, bool):
                x["t"] = min(1, max(0, given))
            elif x["start"] is not None and span > 0:
                x["t"] = (x["start"] - t0) / span
            else:
                x["t"] = i / (len(entries) - 1) if len(entries) > 1 else 0

        objects = self.bind(
            [{"id": x["src"]["id"], "hub": x["path"]["hub"]} for x in entries], lambda it: it["hub"]
        )
        patterns: dict[str, dict] = {}
        trans: dict[str, int] = {}
        session_rows = []
        for x in entries:
            s = x["src"]
            cup = self.cups[x["cup"]]
            path = x["path"]
            p = patterns.get(path["pattern"])
            if p is None:
                p = patterns[path["pattern"]] = {
                    "id": path["pattern"],
                    "signature": path["signature"],
                    "steps": [self.classes[c]["shp"] for c in path["cats"]],
                    "length": len(path["cats"]),
                    "sessions": [],
                    "count": 0,
                }
            p["sessions"].append(s["id"])
            p["count"] += 1
            for i in range(len(path["cats"]) - 1):
                key = f"{path['cats'][i]}|{path['cats'][i + 1]}"
                trans[key] = trans.get(key, 0) + 1
            obj = objects.get(s["id"])
            steps = []
            for i, c in enumerate(path["cats"]):
                step = {"index": i, "shp": self.classes[c]["shp"]}
                if path["at"][i] is not None:
                    step["at"] = path["at"][i]
                steps.append(step)
            row = {
                "id": s["id"],
                "label": s.get("label") or s["id"],
                "t": _round6(x["t"]),
                "bucket": min(nb - 1, max(0, math.floor(x["t"] * nb))),
                "hub": self.classes[path["hub"]]["shp"],
                "object": obj["oid"] if obj else None,
                "path": path["pattern"],
                "steps": steps,
                "outcome": {
                    "cup": x["cup"],
                    "points": cup["points"],
                    "why": list(s.get("why") or []),
                    "plinko": self.plinko_path(s["id"], x["cup"]),
                },
            }
            if s.get("start") is not None:
                row["start"] = s["start"]
            session_rows.append(row)

        occ = self.occurrence([{"t": x["t"], "cats": x["path"]["cats"]} for x in entries], nb)
        cup_rows = []
        for c in self.library["outcomes"]["cups"]:
            n = sum(1 for r in session_rows if r["outcome"]["cup"] == c["id"])
            cup_rows.append({"cup": c["id"], "sessions": n, "points": c["points"] * n})
        neutral = self.library["outcomes"]["neutral"]
        model = {
            "schema": MODEL_SCHEMA,
            "library": LIBRARY_SCHEMA,
            "timeline": {"start": t0 if starts else None, "end": t1 if starts else None, "buckets": nb},
            "objects": sorted(objects.values(), key=lambda o: o["oid"]),
            "sessions": session_rows,
            "patterns": sorted(patterns.values(), key=lambda p: (-p["count"], p["id"])),
            "transitions": sorted(
                (
                    {"from": self.classes[k.split("|")[0]]["shp"], "to": self.classes[k.split("|")[1]]["shp"], "count": n}
                    for k, n in trans.items()
                ),
                key=lambda t: (-t["count"], t["from"], t["to"]),
            ),
            "occurrence": occ,
            "outcomes": {
                "cups": cup_rows,
                "score": sum(r["points"] for r in cup_rows),
                "scored": sum(1 for r in session_rows if r["outcome"]["cup"] != neutral),
                "total": len(session_rows),
            },
        }
        used: set[str] = set()
        for r in session_rows:
            used.add(r["hub"][4:])
            for st in r["steps"]:
                used.add(st["shp"][4:])
        classes = []
        for class_id in sorted(used):
            c = self.classes[class_id]
            entry = {"shp": c["shp"], "id": c["id"], "label": c["label"], "group": c["group"], "color": c["color"], "polycubes": list(c["polycubes"])}
            if c.get("parent"):
                entry["parent"] = c["parent"]
                entry["minor"] = c["minor"]
            classes.append(entry)
        model["classes"] = classes
        return model

    # -- validation --------------------------------------------------------
    def validate(self, model: dict) -> dict:
        errors: list[str] = []
        if not isinstance(model, dict) or model.get("schema") != MODEL_SCHEMA:
            return {"ok": False, "errors": [f"schema must be {MODEL_SCHEMA}"]}
        if model.get("library") != LIBRARY_SCHEMA:
            errors.append(f"library must be {LIBRARY_SCHEMA}")
        known = {c["shp"] for c in self.classes.values()} | {c["shp"] for c in model.get("classes", [])}
        oids: set[str] = set()
        for o in model.get("objects", []):
            if o["oid"] in oids:
                errors.append(f"duplicate object id {o['oid']}")
            oids.add(o["oid"])
            if o["shp"] not in known:
                errors.append(f"object {o['oid']} references unknown shape {o['shp']}")
            if not o["frm"].startswith(f"frm.{o['cat']}."):
                errors.append(f"object {o['oid']} form {o['frm']} does not match class {o['cat']}")
        pattern_ids: set[str] = set()
        for p in model.get("patterns", []):
            pattern_ids.add(p["id"])
            if ">".join(s[4:] for s in p["steps"]) != p["signature"]:
                errors.append(f"pattern {p['id']} signature does not match steps")
            if p["id"] != f"spp.{_hex8(hash32(p['signature']))}":
                errors.append(f"pattern {p['id']} id is not the hash of its signature")
            for s in p["steps"]:
                if s not in known:
                    errors.append(f"pattern {p['id']} references unknown shape {s}")
            if p["count"] != len(p["sessions"]):
                errors.append(f"pattern {p['id']} count does not match sessions")
        for s in model.get("sessions", []):
            if s["path"] not in pattern_ids:
                errors.append(f"session {s['id']} references unknown pattern {s['path']}")
            if s.get("object") and s["object"] not in oids:
                errors.append(f"session {s['id']} references unknown object {s['object']}")
            cup = self.cups.get(s["outcome"]["cup"])
            if cup is None:
                errors.append(f"session {s['id']} has unknown cup {s['outcome']['cup']}")
                continue
            plinko = s["outcome"]["plinko"]
            lanes = plinko["lanes"]
            if len(lanes) != self.rows + 1 or lanes[0] != 0:
                errors.append(f"session {s['id']} plinko lanes malformed")
            for i in range(1, len(lanes)):
                if lanes[i] - lanes[i - 1] not in (0, 1):
                    errors.append(f"session {s['id']} plinko lane step {i} invalid")
            if plinko["bin"] not in cup["bins"]:
                errors.append(f"session {s['id']} plinko bin outside cup {cup['id']}")
            if lanes[-1] != plinko["bin"]:
                errors.append(f"session {s['id']} plinko does not end in its bin")
            if s["outcome"]["points"] != cup["points"]:
                errors.append(f"session {s['id']} points do not match cup {cup['id']}")
        return {"ok": not errors, "errors": errors}

    # -- graph3d projection ------------------------------------------------
    def to_graph(self, model: dict, *, source_file: str = "shape-som", theme: str = "light") -> dict:
        """Project a model into graph3d extraction shape ({nodes, edges}).

        Class, pattern, and cup nodes are ``concept``; sessions are ``data``. Node ids are the
        semantic-object-model ids verbatim. Outcome edges are INFERRED: Plinko walks are seeded
        illustrations and cup assignment may come from text evidence.
        """
        nodes: list[dict] = []
        edges: list[dict] = []
        seen_nodes: set[str] = set()
        seen_edges: set[tuple[str, str, str]] = set()
        objects = {o["node"]: o for o in model.get("objects", [])}

        def ref(class_id: str, form_id: str) -> dict:
            parts = form_id.split(".")
            polycube = parts[-2]
            return {
                "shp": self.classes[class_id]["shp"],
                "frm": form_id,
                "polycube": polycube,
                "orientation": int(parts[-1]),
                "cells": self.cells(polycube),
            }

        def add_node(node_id: str, label: str, file_type: str, class_id: str, form_id: str, meta: dict) -> None:
            if node_id in seen_nodes:
                return
            seen_nodes.add(node_id)
            nodes.append({
                "id": node_id,
                "label": sanitize_label(label),
                "file_type": file_type,
                "source_file": source_file,
                "source_location": None,
                "color": self.color_of(class_id, theme),
                "shape": "polycube",
                "metadata": sanitize_metadata({**meta, "shapeRef": ref(class_id, form_id)}),
            })

        def add_edge(source: str, target: str, relation: str, *, confidence: str = "EXTRACTED",
                     score: float = 1.0, weight: float = 1.0, context: str | None = None) -> None:
            if not source or not target or source == target:
                return
            key = (source, target, relation)
            if key in seen_edges:
                return
            seen_edges.add(key)
            edge = {
                "source": source,
                "target": target,
                "relation": relation,
                "confidence": confidence,
                "confidence_score": score,
                "source_file": source_file,
                "source_location": None,
                "weight": weight,
            }
            if context:
                edge["context"] = context
            edges.append(edge)

        for c in model.get("classes", []):
            cls = self.classes.get(c["id"], c)
            add_node(c["shp"], c["label"], "concept", c["id"], f"frm.{c['id']}.{cls['polycubes'][0]}.0",
                     {"kind": "shape-class", "group": c["group"], "shape_id": c["shp"]})
        for p in model.get("patterns", []):
            hub = p["steps"][0][4:]
            add_node(p["id"], p["signature"], "concept", hub, f"frm.{hub}.{self.classes[hub]['polycubes'][0]}.0",
                     {"kind": "shape-path-pattern", "shape_id": p["id"], "count": p["count"], "length": p["length"]})
            for i, step in enumerate(p["steps"]):
                add_edge(p["id"], step, "contains_step", context=f"step {i + 1}")
        for c in model["outcomes"]["cups"]:
            cup = self.cups[c["cup"]]
            cup_id = f"cup.{c['cup']}"
            if cup_id not in seen_nodes:
                seen_nodes.add(cup_id)
                nodes.append({
                    "id": cup_id,
                    "label": sanitize_label(cup["label"]),
                    "file_type": "concept",
                    "source_file": source_file,
                    "source_location": None,
                    "color": self.cup_color(c["cup"], theme),
                    "shape": "cylinder",
                    "metadata": sanitize_metadata({"kind": "outcome-cup", "points": cup["points"], "sessions": c["sessions"], "shape_id": cup_id}),
                })
        for s in model.get("sessions", []):
            obj = objects[s["id"]]
            hub = s["hub"][4:]
            add_node(obj["oid"], s["label"], "data", hub, obj["frm"], {
                "kind": "shape-session", "shape_id": obj["oid"], "session": s["id"], "t": s["t"],
                "bucket": s["bucket"], "cup": s["outcome"]["cup"], "points": s["outcome"]["points"],
                "plinko": s["outcome"]["plinko"],
            })
            add_edge(obj["oid"], s["hub"], "is_a", context="hub shape")
            add_edge(obj["oid"], s["path"], "follows_path")
            add_edge(obj["oid"], f"cup.{s['outcome']['cup']}", "lands_in", confidence="INFERRED", score=0.7,
                     weight=abs(s["outcome"]["points"]) / 10 or 0.1)
        top = max((t["count"] for t in model.get("transitions", [])), default=1) or 1
        for t in model.get("transitions", []):
            add_edge(t["from"], t["to"], "followed_by", weight=t["count"] / top, context=f"count {t['count']}")
        return {"nodes": nodes, "edges": edges}


def create_shape_model(library: dict | None = None) -> ShapeModel:
    return ShapeModel(library)


def build_shape_model(sessions: list[dict], **options: Any) -> dict:
    """Convenience wrapper: build a shape-som/v1 document with the bundled library."""
    return ShapeModel().build_model(sessions, **options)
