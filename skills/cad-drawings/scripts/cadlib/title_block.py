"""Title-block field label extraction for ``info --conventions`` (labels only, never values)."""

from __future__ import annotations

import contextlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ezdxf.entities import Insert
from ezdxf.lldxf import const
from ezdxf.math import Matrix44, Vec3

from .entities import anchor_of, entity_text
from .printing import MAX_NESTING, DocModel
from .sheet_frame import (
    MAX_EXPANDED_ENTITIES,
    RECT_TOL_MM,
    Box,
    ExpansionBudget,
    _area,
    _Line,
    _pair_lines,
    _polyline_box,
    _walk,
    find_frame,
    paper_setup,
    text_box,
    unprintable_layers,
)
from .util import Deadline, r4

if TYPE_CHECKING:
    from ezdxf.document import Drawing

_WS = re.compile(r"\s+")
_SUBFRAME_MIN_RATIO = 0.02
_SUBFRAME_MAX_RATIO = 0.45
_FALLBACK_LEFT_FRAC = 0.45
_FALLBACK_HEIGHT_FRAC = 0.35
_COLON_LABEL_MAX_LEN = 40
_BARE_LABEL_MAX_LEN = 32


def _norm_ws(text: str) -> str:
    return _WS.sub(" ", text).strip()


def _transform_xy(x: float, y: float, matrices: tuple[Matrix44, ...]) -> tuple[float, float]:
    if not matrices:
        return x, y
    pt = Vec3(x, y, 0.0)
    for matrix in matrices:
        pt = matrix.transform(pt)
    return float(pt.x), float(pt.y)


def _entity_anchor(entity: Any, matrices: tuple[Matrix44, ...]) -> list[float] | None:
    box = text_box(entity)
    if box is not None:
        if not matrices:
            return [r4(box[0]), r4(box[1])]
        corners = ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3]))
        pts = [_transform_xy(x, y, matrices) for x, y in corners]
        return [r4(min(p[0] for p in pts)), r4(min(p[1] for p in pts))]

    pt_xy: tuple[float, float] | None = None
    with contextlib.suppress(Exception):
        placement = entity.get_placement()
        if placement and len(placement) > 1 and placement[1] is not None:
            pt_xy = (float(placement[1].x), float(placement[1].y))
    if pt_xy is None:
        raw = anchor_of(entity)
        if raw is not None:
            pt_xy = (float(raw[0]), float(raw[1]))
    if pt_xy is None:
        return None
    x, y = _transform_xy(pt_xy[0], pt_xy[1], matrices)
    return [r4(x), r4(y)]


# --------------------------------------------------------------------------------------
# attribute extraction (paper-space repeated blocks and nested inserts)
# --------------------------------------------------------------------------------------


@dataclass
class _AttrGroup:
    block: str
    label: str
    layouts: list[str] = field(default_factory=list)
    _layout_set: set[str] = field(default_factory=set)
    anchor: list[float] | None = None
    prompt: str = ""
    values: list[str] = field(default_factory=list)
    invisible_flags: list[bool] = field(default_factory=list)
    constant_flags: list[bool] = field(default_factory=list)

    def add(
        self,
        layout_name: str,
        value: str,
        anchor: list[float] | None,
        *,
        prompt: str,
        invisible: bool,
        constant: bool,
    ) -> None:
        if layout_name not in self._layout_set:
            self._layout_set.add(layout_name)
            self.layouts.append(layout_name)
        if self.anchor is None and anchor is not None:
            self.anchor = anchor
        if not self.prompt and prompt:
            self.prompt = prompt
        self.values.append(value)
        self.invisible_flags.append(invisible)
        self.constant_flags.append(constant)


def _extract_attributes(
    doc: Drawing,
    model: DocModel,
    unprintable: frozenset[str],
    deadline: Deadline | None,
) -> list[dict[str, Any]]:
    layout_inserts: list[tuple[str, list[tuple[Any, str]]]] = []
    block_layouts: dict[str, set[str]] = defaultdict(set)

    for layout_name in model.paper_names:
        if deadline is not None:
            deadline.check()
        layout = doc.layouts.get(layout_name)
        direct: list[tuple[Any, str]] = []
        for entity in layout:
            if not isinstance(entity, Insert):
                continue
            if entity.mcount > 1:
                continue
            layer = str(entity.dxf.get("layer", "0"))
            if layer.lower() in unprintable:
                continue
            direct.append((entity, layer))
            block_layouts[str(entity.dxf.name).lower()].add(layout_name)
        layout_inserts.append((layout_name, direct))

    min_layouts = max(1, len(model.paper_names) // 2)
    repeated = {key for key, names in block_layouts.items() if len(names) >= min_layouts}
    if not repeated:
        return []

    groups: dict[tuple[str, str], _AttrGroup] = {}

    def record(
        layout_name: str,
        block_name: str,
        tag: str,
        value: str,
        anchor: list[float] | None,
        *,
        prompt: str,
        invisible: bool,
        constant: bool,
    ) -> None:
        key = (block_name.lower(), tag.upper())
        group = groups.get(key)
        if group is None:
            group = _AttrGroup(block=block_name, label=tag)
            groups[key] = group
        group.add(
            layout_name,
            value,
            anchor,
            prompt=prompt,
            invisible=invisible,
            constant=constant,
        )

    def visit(
        layout_name: str,
        insert: Any,
        eff_layer: str,
        parent_matrices: tuple[Matrix44, ...],
        active: frozenset[str],
        depth: int,
        budget: ExpansionBudget,
    ) -> None:
        if deadline is not None:
            deadline.check()
        if depth > MAX_NESTING or insert.mcount > 1 or budget.exhausted:
            return
        blk_name = str(insert.dxf.name)
        blk_key = blk_name.lower()
        if blk_key in active:
            return
        blk = doc.blocks.get(blk_name)
        if blk is None:
            return
        canonical_block = str(blk.name)

        try:
            insert_matrix = insert.matrix44()
        except (ValueError, ZeroDivisionError, AttributeError):
            insert_matrix = Matrix44()
        child_matrices = (insert_matrix, *parent_matrices)

        attdefs: list[Any] = [e for e in blk if e.dxftype() == "ATTDEF"]
        attdefs_by_tag: dict[str, Any] = {}
        for attdef in attdefs:
            tag = str(attdef.dxf.get("tag", "")).strip()
            if tag:
                attdefs_by_tag.setdefault(tag.upper(), attdef)

        seen_tags: set[str] = set()
        for attrib in insert.attribs:
            tag = str(attrib.dxf.get("tag", "")).strip()
            if not tag:
                continue
            tag_key = tag.upper()
            seen_tags.add(tag_key)
            attdef = attdefs_by_tag.get(tag_key)
            prompt = str(attdef.dxf.get("prompt", "")).strip() if attdef is not None else ""
            plain, _ = entity_text(attrib)
            val = _norm_ws(plain or "")
            flags = int(attrib.dxf.get("flags", 0))
            is_invis = bool(getattr(attrib, "is_invisible", False)) or bool(
                flags & const.ATTRIB_INVISIBLE
            )
            is_const = bool(flags & const.ATTRIB_CONST)
            anchor = _entity_anchor(attrib, parent_matrices)
            record(
                layout_name,
                canonical_block,
                tag,
                val,
                anchor,
                prompt=prompt,
                invisible=is_invis,
                constant=is_const,
            )

        for attdef in attdefs:
            tag = str(attdef.dxf.get("tag", "")).strip()
            if not tag:
                continue
            tag_key = tag.upper()
            if tag_key in seen_tags:
                continue
            seen_tags.add(tag_key)
            flags = int(attdef.dxf.get("flags", 0))
            is_const = bool(flags & const.ATTRIB_CONST)
            if not is_const and depth == 0:
                continue
            is_invis = bool(flags & const.ATTRIB_INVISIBLE)
            prompt = str(attdef.dxf.get("prompt", "")).strip()
            plain, _ = entity_text(attdef)
            val = _norm_ws(plain or "")
            anchor = _entity_anchor(attdef, child_matrices)
            record(
                layout_name,
                canonical_block,
                tag,
                val,
                anchor,
                prompt=prompt,
                invisible=is_invis,
                constant=is_const,
            )

        if depth >= MAX_NESTING or budget.exhausted:
            return
        if not budget.take(len(blk)):
            return
        next_active = active | {blk_key}
        for child in blk:
            if not isinstance(child, Insert) or child.mcount > 1:
                continue
            raw_layer = str(child.dxf.get("layer", "0"))
            child_layer = eff_layer if raw_layer == "0" else raw_layer
            if child_layer.lower() in unprintable:
                continue
            visit(
                layout_name,
                child,
                child_layer,
                child_matrices,
                next_active,
                depth + 1,
                budget,
            )

    for layout_name, direct in layout_inserts:
        budget = ExpansionBudget(MAX_EXPANDED_ENTITIES)
        for insert, layer in direct:
            if str(insert.dxf.name).lower() not in repeated:
                continue
            visit(layout_name, insert, layer, (), frozenset(), 0, budget)

    entries: list[dict[str, Any]] = []
    for group in groups.values():
        empty = all(v == "" for v in group.values)
        shared = len(group.layouts) >= 2 and not empty and len(set(group.values)) == 1
        entry: dict[str, Any] = {
            "label": group.label,
            "kind": "attribute",
            "block": group.block,
            "layouts": group.layouts,
            "anchor": group.anchor,
            "empty": empty,
            "shared": shared,
        }
        if group.prompt:
            entry["prompt"] = group.prompt
        if group.invisible_flags and all(group.invisible_flags):
            entry["invisible"] = True
        if group.constant_flags and all(group.constant_flags):
            entry["constant"] = True
        entries.append(entry)
    return entries


# --------------------------------------------------------------------------------------
# loose text-pair extraction (paper-space TEXT / MTEXT inside the title-block region)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _TextItem:
    idx: int
    norm: str
    single_line: bool
    box: Box
    cx: float
    cy: float
    w: float
    h: float


@dataclass
class _PairGroup:
    label: str
    layouts: list[str] = field(default_factory=list)
    _layout_set: set[str] = field(default_factory=set)
    anchor: list[float] | None = None
    values: list[str] = field(default_factory=list)

    def add(self, layout_name: str, anchor: list[float], value: str) -> None:
        if layout_name not in self._layout_set:
            self._layout_set.add(layout_name)
            self.layouts.append(layout_name)
        if self.anchor is None:
            self.anchor = anchor
        self.values.append(value)


def _find_subframe(
    layout: Any,
    outer_box: Box,
    unit: float,
    unprintable: frozenset[str],
    deadline: Deadline | None,
) -> Box | None:
    ox1, oy1, ox2, oy2 = outer_box
    ow, oh = ox2 - ox1, oy2 - oy1
    outer_area = ow * oh
    if outer_area <= 1e-9:
        return None

    tol = RECT_TOL_MM / unit
    edge_tol = max(5.0 / unit, 0.05 * min(ow, oh))
    min_line = max(5.0 / unit, 0.05 * min(ow, oh))
    budget = ExpansionBudget(MAX_EXPANDED_ENTITIES)

    candidates: list[Box] = []
    horizontals: list[_Line] = []
    verticals: list[_Line] = []

    for entity, layer, handle in _walk(layout, unprintable, deadline, budget):
        kind = entity.dxftype()
        if kind in ("LWPOLYLINE", "POLYLINE"):
            box = _polyline_box(entity, tol)
            if box is not None:
                candidates.append(box)
        elif kind == "LINE":
            a, b = entity.dxf.start, entity.dxf.end
            dx, dy = abs(b.x - a.x), abs(b.y - a.y)
            if dy <= tol and dx >= min_line:
                lo, hi = min(a.x, b.x), max(a.x, b.x)
                if (
                    lo >= ox1 - edge_tol
                    and hi <= ox2 + edge_tol
                    and oy1 - edge_tol <= a.y <= oy2 + edge_tol
                ):
                    horizontals.append(_Line(a.y, lo, hi, handle, layer))
            elif dx <= tol and dy >= min_line:
                lo, hi = min(a.y, b.y), max(a.y, b.y)
                if (
                    lo >= oy1 - edge_tol
                    and hi <= oy2 + edge_tol
                    and ox1 - edge_tol <= a.x <= ox2 + edge_tol
                ):
                    verticals.append(_Line(a.x, lo, hi, handle, layer))

    for box, _parts in _pair_lines(horizontals, verticals, tol):
        candidates.append(box)

    qualifying: list[Box] = []
    for box in candidates:
        bx1, by1, bx2, by2 = box
        if (
            bx1 < ox1 - edge_tol
            or by1 < oy1 - edge_tol
            or bx2 > ox2 + edge_tol
            or by2 > oy2 + edge_tol
        ):
            continue
        area = _area(box)
        if area < _SUBFRAME_MIN_RATIO * outer_area or area > _SUBFRAME_MAX_RATIO * outer_area:
            continue
        if abs(by1 - oy1) <= edge_tol or abs(bx2 - ox2) <= edge_tol:
            qualifying.append(box)

    if not qualifying:
        return None
    qualifying.sort(key=lambda b: (-_area(b), b[0], b[1], b[2], b[3]))
    return qualifying[0]


def _title_block_region(
    layout: Any,
    unprintable: frozenset[str],
    deadline: Deadline | None,
) -> tuple[Box | None, float]:
    setup = paper_setup(layout)
    unit = (setup.unit_mm or 1.0) if setup is not None else 1.0
    frame = (
        find_frame(
            layout,
            setup,
            unprintable=unprintable,
            deadline=deadline,
            budget=ExpansionBudget(MAX_EXPANDED_ENTITIES),
        )
        if setup is not None
        else None
    )
    outer_box = frame.box if frame is not None else (setup.paper_box if setup is not None else None)
    if outer_box is None:
        return None, unit
    ox1, oy1, ox2, oy2 = outer_box
    ow, oh = ox2 - ox1, oy2 - oy1
    if ow <= 1e-9 or oh <= 1e-9:
        return None, unit

    subframe = _find_subframe(layout, outer_box, unit, unprintable, deadline)
    if subframe is not None:
        return subframe, unit

    fallback = (
        ox1 + _FALLBACK_LEFT_FRAC * ow,
        oy1,
        ox2,
        oy1 + _FALLBACK_HEIGHT_FRAC * oh,
    )
    return fallback, unit


def _collect_region_texts(
    layout: Any,
    tb_box: Box,
    unprintable: frozenset[str],
    deadline: Deadline | None,
) -> list[_TextItem]:
    tx1, ty1, tx2, ty2 = tb_box
    eps = 1e-6
    items: list[_TextItem] = []
    for idx, entity in enumerate(layout):
        if deadline is not None and idx % 500 == 0:
            deadline.check()
        kind = entity.dxftype()
        if kind not in ("TEXT", "MTEXT"):
            continue
        if str(entity.dxf.get("layer", "0")).lower() in unprintable:
            continue
        plain, _ = entity_text(entity)
        if plain is None:
            continue
        stripped = plain.strip()
        if not stripped:
            continue
        box = text_box(entity)
        if box is None:
            continue
        cx = (box[0] + box[2]) * 0.5
        cy = (box[1] + box[3]) * 0.5
        if not (tx1 - eps <= cx <= tx2 + eps and ty1 - eps <= cy <= ty2 + eps):
            continue
        single_line = "\n" not in stripped and "\r" not in stripped
        norm = _norm_ws(stripped)
        if not norm:
            continue
        w = max(box[2] - box[0], 0.0)
        h = max(box[3] - box[1], 1e-3)
        items.append(
            _TextItem(idx=idx, norm=norm, single_line=single_line, box=box, cx=cx, cy=cy, w=w, h=h)
        )
    items.sort(key=lambda it: (-it.cy, it.box[0], it.idx))
    return items


def _find_value_neighbor(
    label_item: _TextItem,
    candidates: list[_TextItem],
    tb_box: Box,
    unit: float,
) -> _TextItem | None:
    tb_w = tb_box[2] - tb_box[0]
    lx1, ly1, lx2, ly2 = label_item.box
    lw, lh = label_item.w, label_item.h
    tol = max(0.5 / unit, 0.25 * lh)
    max_right_gap = min(tb_w * 0.65, max(15.0 * lh, 40.0 / unit))

    right_hits: list[tuple[float, float, float, float, _TextItem]] = []
    for cand in candidates:
        vx1, vy1, _vx2, vy2 = cand.box
        vh = cand.h
        v_overlap = min(ly2, vy2) - max(ly1, vy1)
        if abs(cand.cy - label_item.cy) > max(lh, vh) * 0.85 and v_overlap <= 0.0:
            continue
        if vx1 < lx1 or vx1 < lx2 - tol:
            continue
        gap = vx1 - lx2
        if gap <= max_right_gap:
            right_hits.append((max(gap, 0.0), abs(cand.cy - label_item.cy), vx1, -vy1, cand))

    if right_hits:
        right_hits.sort(key=lambda item: item[:4])
        return right_hits[0][4]

    below_hits: list[tuple[float, float, float, float, _TextItem]] = []
    for cand in candidates:
        vx1, vy1, vx2, vy2 = cand.box
        vh = cand.h
        if cand.cy >= label_item.cy:
            continue
        h_overlap = min(lx2, vx2) - max(lx1, vx1)
        if h_overlap <= 0.0 and abs(vx1 - lx1) > max(lw, 4.0 * lh):
            continue
        v_gap = ly1 - vy2
        if -tol <= v_gap <= max(3.5 * lh, 2.0 * vh):
            below_hits.append((max(v_gap, 0.0), abs(vx1 - lx1), vx1, -vy1, cand))

    if below_hits:
        below_hits.sort(key=lambda item: item[:4])
        return below_hits[0][4]
    return None


def _is_colon_label(item: _TextItem) -> str | None:
    if not item.single_line or not item.norm.endswith(":"):
        return None
    label = item.norm[:-1].strip()
    if not label or len(label) > _COLON_LABEL_MAX_LEN:
        return None
    if not any(ch.isalnum() for ch in label):
        return None
    return label


def _is_bare_label_candidate(item: _TextItem) -> bool:
    if not item.single_line or item.norm.endswith(":"):
        return False
    if not (1 <= len(item.norm) <= _BARE_LABEL_MAX_LEN):
        return False
    return any(ch.isalpha() for ch in item.norm)


def _extract_text_pairs(
    doc: Drawing,
    model: DocModel,
    unprintable: frozenset[str],
    deadline: Deadline | None,
) -> list[dict[str, Any]]:
    detections: list[tuple[str, str, list[float], str]] = []
    remaining_per_layout: list[tuple[str, list[_TextItem], Box, float]] = []

    for layout_name in model.paper_names:
        if deadline is not None:
            deadline.check()
        layout = doc.layouts.get(layout_name)
        tb_box, unit = _title_block_region(layout, unprintable, deadline)
        if tb_box is None:
            continue
        items = _collect_region_texts(layout, tb_box, unprintable, deadline)
        if not items:
            continue

        colon_labels: list[tuple[_TextItem, str]] = []
        colon_ids: set[int] = set()
        for item in items:
            label = _is_colon_label(item)
            if label is not None:
                colon_labels.append((item, label))
                colon_ids.add(item.idx)

        consumed_ids: set[int] = set()
        for lbl_item, label in colon_labels:
            candidates = [c for c in items if c.idx not in colon_ids and c.idx not in consumed_ids]
            val_item = _find_value_neighbor(lbl_item, candidates, tb_box, unit)
            val = ""
            if val_item is not None:
                val = val_item.norm
                consumed_ids.add(val_item.idx)
            anchor = [r4(lbl_item.box[0]), r4(lbl_item.box[1])]
            detections.append((label, layout_name, anchor, val))

        if len(model.paper_names) >= 2:
            pool = [c for c in items if c.idx not in colon_ids and c.idx not in consumed_ids]
            if pool:
                remaining_per_layout.append((layout_name, pool, tb_box, unit))

    if len(model.paper_names) >= 2 and remaining_per_layout:
        sig_b_groups: dict[tuple[str, int, int], list[tuple[str, str, list[float], str]]] = (
            defaultdict(list)
        )
        for layout_name, pool, tb_box, unit in remaining_per_layout:
            for item in pool:
                if not _is_bare_label_candidate(item):
                    continue
                others = [c for c in pool if c.idx != item.idx]
                val_item = _find_value_neighbor(item, others, tb_box, unit)
                if val_item is None or not val_item.norm:
                    continue
                pos_tol = max(2.0 / unit, 0.5 * item.h)
                sig_key = (item.norm.lower(), round(item.cx / pos_tol), round(item.cy / pos_tol))
                anchor = [r4(item.box[0]), r4(item.box[1])]
                sig_b_groups[sig_key].append((item.norm, layout_name, anchor, val_item.norm))

        for records in sig_b_groups.values():
            distinct_layouts = {rec[1] for rec in records}
            distinct_values = {rec[3] for rec in records if rec[3]}
            if len(distinct_layouts) >= 2 and len(distinct_values) >= 2:
                detections.extend(records)

    if not detections:
        return []

    tab_order = {name: i for i, name in enumerate(model.paper_names)}
    detections.sort(key=lambda rec: tab_order.get(rec[1], len(tab_order)))

    groups: dict[str, _PairGroup] = {}
    for label, layout_name, anchor, val in detections:
        label_key = label.lower()
        group = groups.get(label_key)
        if group is None:
            group = _PairGroup(label=label)
            groups[label_key] = group
        group.add(layout_name, anchor, val)

    entries: list[dict[str, Any]] = []
    for group in groups.values():
        empty = all(v == "" for v in group.values)
        shared = len(group.layouts) >= 2 and not empty and len(set(group.values)) == 1
        entries.append(
            {
                "label": group.label,
                "kind": "text_pair",
                "layouts": group.layouts,
                "anchor": group.anchor,
                "empty": empty,
                "shared": shared,
            }
        )
    return entries


# --------------------------------------------------------------------------------------
# public entry point
# --------------------------------------------------------------------------------------


def _anchor_sort_key(anchor: list[float] | None) -> tuple[int, float, float]:
    if anchor is None:
        return (1, 0.0, 0.0)
    return (0, -anchor[1], anchor[0])


def extract_title_block_fields(
    doc: Drawing,
    model: DocModel,
    *,
    deadline: Deadline | None = None,
) -> list[dict[str, Any]]:
    """Extract title-block field labels (never values) from paper-space layouts."""
    if not model.paper_names:
        return []
    unprintable = unprintable_layers(doc.layers)
    attr_entries = _extract_attributes(doc, model, unprintable, deadline)
    pair_entries = _extract_text_pairs(doc, model, unprintable, deadline)
    attr_entries.sort(
        key=lambda e: (e["block"].lower(), *_anchor_sort_key(e["anchor"]), e["label"].lower())
    )
    pair_entries.sort(key=lambda e: (*_anchor_sort_key(e["anchor"]), e["label"].lower()))
    return attr_entries + pair_entries
