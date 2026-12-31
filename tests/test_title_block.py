"""Title-block field label extraction in ``info --conventions`` (Issue #6)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import ezdxf
import pytest
from ezdxf import const, units
from ezdxf.document import Drawing

SKILL = Path(__file__).resolve().parents[1] / "skills" / "cad-drawings"
sys.path.insert(0, str(SKILL / "scripts"))

from cadlib import drawing_info, dxf
from cadlib.drawing import Loaded
from cadlib.result import ExitCode, Result

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PAPER_A3 = (420.0, 297.0)
OUTER_BORDER = [(10.0, 10.0), (410.0, 10.0), (410.0, 287.0), (10.0, 287.0)]
TB_BOX = [(285.0, 10.0), (410.0, 10.0), (410.0, 50.0), (285.0, 50.0)]


@pytest.fixture
def runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "runs"
    monkeypatch.setenv("CAD_DRAWINGS_RUNS", str(base))
    return base


def _run_info(path: Path, runs: Path, *, conventions: bool = True) -> dict[str, Any]:
    parser = argparse.ArgumentParser()
    command = dxf.COMMANDS["info"]
    command.add_arguments(parser)
    argv = [str(path), "--run-dir", str(runs)]
    if conventions:
        argv.append("--conventions")
    result: Result = command.run(parser.parse_args(argv))
    assert result.exit_code == ExitCode.OK
    return json.loads(  # type: ignore[no-any-return]
        Path(result.outputs["info"]["path"]).read_text(encoding="utf-8")
    )


def _new_a3_doc(layout_names: tuple[str, ...]) -> tuple[Drawing, list[Any]]:
    doc = ezdxf.new("R2013")
    doc.units = units.MM
    doc.layers.add("TB-FRAME", color=7)
    doc.layers.add("TB-TEXT", color=7)
    doc.layouts.rename("Layout1", layout_names[0])
    layouts: list[Any] = [doc.layouts.get(layout_names[0])] + [
        doc.layouts.new(name) for name in layout_names[1:]
    ]
    for layout in layouts:
        layout.page_setup(size=PAPER_A3, margins=(10, 10, 10, 10), units="mm", device="None")
    return doc, layouts


def _build_conventions(doc: Drawing, path: Path) -> dict[str, Any]:
    doc.saveas(path)
    info = drawing_info.build_info(Loaded(doc=doc, source=path, dxf_path=path), conventions=True)
    return info["conventions"]  # type: ignore[no-any-return]


def _by_label(fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    for item in fields:
        label = item["label"]
        assert label not in mapping, f"duplicate label {label!r} in {fields}"
        mapping[label] = item
    return mapping


def _assert_anchor(anchor: Any) -> None:
    assert isinstance(anchor, list) and len(anchor) == 2
    assert all(isinstance(coord, (int, float)) and not isinstance(coord, bool) for coord in anchor)


def _assert_no_values_leaked(conventions: dict[str, Any], forbidden_values: list[str]) -> None:
    blob_ascii = json.dumps(conventions)
    blob_utf8 = json.dumps(conventions, ensure_ascii=False)
    for value in forbidden_values:
        assert value not in blob_ascii, f"value {value!r} leaked into conventions JSON"
        assert value not in blob_utf8, f"value {value!r} leaked into conventions JSON"


def test_sheet_set_info_conventions_lists_title_block_fields_without_values(
    fixtures_dir: Path, truth: dict[str, Any], runs: Path
) -> None:
    info = _run_info(fixtures_dir / "sheet_set.dxf", runs, conventions=True)
    conv = info["conventions"]
    fields = conv["title_block_fields"]
    by_label = _by_label(fields)

    truth_layouts = truth["files"]["sheet_set.dxf"]["layouts"]
    expected_layouts = [lay["name"] for lay in truth_layouts]
    expected_labels = set(truth_layouts[0]["title_block"])
    assert expected_layouts == ["Sheet-A", "Sheet-B"]
    assert expected_labels == {"DRAWN", "DATE", "REV", "TITLE"}
    assert set(by_label) == expected_labels

    for label in expected_labels:
        entry = by_label[label]
        assert entry["kind"] == "text_pair"
        assert entry["layouts"] == expected_layouts
        assert entry["empty"] is False
        assert entry["shared"] is False
        _assert_anchor(entry["anchor"])

    assert all("FIRE" not in label for label in by_label)
    _assert_no_values_leaked(
        conv,
        [
            "A. Drafter",
            "B. Drafter",
            "2026-01-15",
            "2026-01-16",
            "GROUND FLOOR PLAN",
            "UPPER FLOOR PLAN",
        ],
    )


def test_attributed_paper_space_block_collects_tags_prompts_and_flags(tmp_path: Path) -> None:
    doc, layouts = _new_a3_doc(("Sheet-1", "Sheet-2"))
    blk = doc.blocks.new("TB_STD")
    blk.add_lwpolyline(
        [(0.0, 0.0), (125.0, 0.0), (125.0, 40.0), (0.0, 40.0)],
        close=True,
        dxfattribs={"layer": "TB-FRAME"},
    )
    blk.add_attdef(
        "DWG_NO",
        (5.0, 34.0),
        text="",
        dxfattribs={"prompt": "Drawing number", "height": 3.0, "layer": "TB-TEXT"},
    )
    blk.add_attdef(
        "PROJECT",
        (5.0, 26.0),
        text="",
        dxfattribs={"prompt": "Project code", "height": 3.0, "layer": "TB-TEXT"},
    )
    blk.add_attdef(
        "CHECKED",
        (5.0, 18.0),
        text="",
        dxfattribs={"prompt": "", "height": 3.0, "layer": "TB-TEXT"},
    )
    blk.add_attdef(
        "INTERNAL_ID",
        (5.0, 10.0),
        text="",
        dxfattribs={
            "prompt": "",
            "height": 2.5,
            "layer": "TB-TEXT",
            "flags": const.ATTRIB_INVISIBLE,
        },
    )
    blk.add_attdef(
        "STD_CODE",
        (70.0, 10.0),
        text="ISO-7200",
        dxfattribs={
            "prompt": "",
            "height": 2.5,
            "layer": "TB-TEXT",
            "flags": const.ATTRIB_CONST,
        },
    )

    per_sheet = (
        {"DWG_NO": "A-101", "PROJECT": "PRJ-42", "CHECKED": "", "INTERNAL_ID": "X-9"},
        {"DWG_NO": "A-102", "PROJECT": "PRJ-42", "CHECKED": "   ", "INTERNAL_ID": "X-9"},
    )
    for layout, values in zip(layouts, per_sheet, strict=True):
        layout.add_lwpolyline(OUTER_BORDER, close=True, dxfattribs={"layer": "TB-FRAME"})
        ref = layout.add_blockref("TB_STD", (285.0, 10.0), dxfattribs={"layer": "TB-FRAME"})
        ref.add_auto_attribs(values)
        ref.delete_attrib("STD_CODE")
        internal = next(a for a in ref.attribs if a.dxf.tag == "INTERNAL_ID")
        internal.is_invisible = True

    conv = _build_conventions(doc, tmp_path / "attrib_tb.dxf")
    by_label = _by_label(conv["title_block_fields"])
    assert set(by_label) == {"DWG_NO", "PROJECT", "CHECKED", "INTERNAL_ID", "STD_CODE"}

    for entry in by_label.values():
        assert entry["kind"] == "attribute"
        assert entry["block"] == "TB_STD"
        assert entry["layouts"] == ["Sheet-1", "Sheet-2"]
        _assert_anchor(entry["anchor"])

    assert by_label["DWG_NO"]["empty"] is False
    assert by_label["DWG_NO"]["shared"] is False
    assert by_label["DWG_NO"]["prompt"] == "Drawing number"
    assert "invisible" not in by_label["DWG_NO"]
    assert "constant" not in by_label["DWG_NO"]

    assert by_label["PROJECT"]["empty"] is False
    assert by_label["PROJECT"]["shared"] is True
    assert by_label["PROJECT"]["prompt"] == "Project code"
    assert "invisible" not in by_label["PROJECT"]
    assert "constant" not in by_label["PROJECT"]

    assert by_label["CHECKED"]["empty"] is True
    assert by_label["CHECKED"]["shared"] is False
    assert "prompt" not in by_label["CHECKED"]
    assert "invisible" not in by_label["CHECKED"]
    assert "constant" not in by_label["CHECKED"]

    assert by_label["INTERNAL_ID"]["invisible"] is True
    assert by_label["INTERNAL_ID"]["shared"] is True
    assert by_label["INTERNAL_ID"]["empty"] is False
    assert "constant" not in by_label["INTERNAL_ID"]

    assert by_label["STD_CODE"]["constant"] is True
    assert by_label["STD_CODE"]["empty"] is False
    assert by_label["STD_CODE"]["shared"] is True
    assert "invisible" not in by_label["STD_CODE"]

    _assert_no_values_leaked(conv, ["A-101", "A-102", "PRJ-42", "X-9", "ISO-7200"])


def test_nested_attributed_title_block_inside_border_block(tmp_path: Path) -> None:
    doc, layouts = _new_a3_doc(("L1", "L2"))

    inner = doc.blocks.new("TB_INNER")
    inner.add_lwpolyline(
        [(0.0, 0.0), (125.0, 0.0), (125.0, 40.0), (0.0, 40.0)],
        close=True,
        dxfattribs={"layer": "TB-FRAME"},
    )
    inner.add_attdef(
        "SHEET_NO",
        (5.0, 20.0),
        text="S-01",
        dxfattribs={"prompt": "Sheet", "height": 3.0, "layer": "TB-TEXT"},
    )
    inner.add_attdef(
        "REV",
        (5.0, 8.0),
        text="0",
        dxfattribs={"height": 3.0, "layer": "TB-TEXT", "flags": const.ATTRIB_CONST},
    )

    outer = doc.blocks.new("SHEET_A3")
    outer.add_lwpolyline(OUTER_BORDER, close=True, dxfattribs={"layer": "TB-FRAME"})
    nested_ref = outer.add_blockref("TB_INNER", (285.0, 10.0), dxfattribs={"layer": "TB-FRAME"})
    nested_ref.add_auto_attribs({"SHEET_NO": "S-01"})
    nested_ref.delete_attrib("REV")

    for layout in layouts:
        layout.add_blockref("SHEET_A3", (0.0, 0.0), dxfattribs={"layer": "TB-FRAME"})

    conv = _build_conventions(doc, tmp_path / "nested_tb.dxf")
    by_label = _by_label(conv["title_block_fields"])
    assert set(by_label) == {"SHEET_NO", "REV"}

    for entry in by_label.values():
        assert entry["kind"] == "attribute"
        assert entry["block"] == "TB_INNER"
        assert entry["layouts"] == ["L1", "L2"]
        _assert_anchor(entry["anchor"])

    assert by_label["SHEET_NO"]["prompt"] == "Sheet"
    assert by_label["SHEET_NO"]["empty"] is False
    assert by_label["SHEET_NO"]["shared"] is True
    assert by_label["REV"]["constant"] is True
    assert by_label["REV"]["empty"] is False
    assert by_label["REV"]["shared"] is True
    _assert_no_values_leaked(conv, ["S-01"])


def test_loose_text_fallback_bottom_right_without_subframe(tmp_path: Path) -> None:
    doc, layouts = _new_a3_doc(("Sheet-1",))
    layout = layouts[0]
    layout.add_lwpolyline(OUTER_BORDER, close=True, dxfattribs={"layer": "TB-FRAME"})

    layout.add_text("DRAWN:", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (300.0, 30.0)})
    layout.add_text(
        "J. Smith", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (330.0, 30.0)}
    )
    layout.add_text("DATE:", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (300.0, 22.0)})
    layout.add_text(
        "2026-05-01", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (300.0, 16.0)}
    )
    layout.add_text(
        "APPROVED:", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (360.0, 22.0)}
    )

    # Top-left note outside the bottom-right fallback region must be excluded.
    layout.add_text("NOTE:", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (20.0, 260.0)})
    layout.add_text(
        "Do not scale", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (45.0, 260.0)}
    )

    conv = _build_conventions(doc, tmp_path / "fallback_tb.dxf")
    by_label = _by_label(conv["title_block_fields"])
    assert set(by_label) == {"DRAWN", "DATE", "APPROVED"}
    assert "NOTE" not in by_label

    for entry in by_label.values():
        assert entry["kind"] == "text_pair"
        assert entry["layouts"] == ["Sheet-1"]
        assert entry["shared"] is False
        _assert_anchor(entry["anchor"])

    assert by_label["DRAWN"]["empty"] is False
    assert by_label["DATE"]["empty"] is False
    assert by_label["APPROVED"]["empty"] is True
    _assert_no_values_leaked(conv, ["J. Smith", "2026-05-01", "Do not scale"])


def test_cross_layout_colonless_loose_labels(tmp_path: Path) -> None:
    doc, layouts = _new_a3_doc(("Sheet-1", "Sheet-2"))
    values_by_sheet = (
        {"SCALE": "1:50", "SHEET": "1/2"},
        {"SCALE": "1:100", "SHEET": "2/2"},
    )
    for layout, values in zip(layouts, values_by_sheet, strict=True):
        layout.add_lwpolyline(OUTER_BORDER, close=True, dxfattribs={"layer": "TB-FRAME"})
        layout.add_lwpolyline(TB_BOX, close=True, dxfattribs={"layer": "TB-FRAME"})

        layout.add_text(
            "SCALE", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (290.0, 38.0)}
        )
        layout.add_text(
            values["SCALE"], height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (320.0, 38.0)}
        )
        layout.add_text(
            "SHEET", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (290.0, 28.0)}
        )
        layout.add_text(
            values["SHEET"], height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (320.0, 28.0)}
        )
        layout.add_text(
            "ALL DIMENSIONS IN MM",
            height=2.5,
            dxfattribs={"layer": "TB-TEXT", "insert": (290.0, 14.0)},
        )

    conv = _build_conventions(doc, tmp_path / "colonless_tb.dxf")
    by_label = _by_label(conv["title_block_fields"])
    assert set(by_label) == {"SCALE", "SHEET"}
    assert "ALL DIMENSIONS IN MM" not in by_label

    for label in ("SCALE", "SHEET"):
        entry = by_label[label]
        assert entry["kind"] == "text_pair"
        assert entry["layouts"] == ["Sheet-1", "Sheet-2"]
        assert entry["shared"] is False
        assert entry["empty"] is False
        _assert_anchor(entry["anchor"])

    _assert_no_values_leaked(conv, ["1:50", "1:100", "1/2", "2/2"])


def test_mixed_drawing_and_unicode_labels(tmp_path: Path) -> None:
    doc, layouts = _new_a3_doc(("Sheet-1",))
    layout = layouts[0]

    blk = doc.blocks.new("TB_MAIN")
    blk.add_attdef(
        "TAG_A",
        (5.0, 5.0),
        text="",
        dxfattribs={"prompt": "Tag A", "height": 3.0, "layer": "TB-TEXT"},
    )

    layout.add_lwpolyline(OUTER_BORDER, close=True, dxfattribs={"layer": "TB-FRAME"})
    layout.add_lwpolyline(TB_BOX, close=True, dxfattribs={"layer": "TB-FRAME"})
    ref = layout.add_blockref("TB_MAIN", (285.0, 10.0), dxfattribs={"layer": "TB-FRAME"})
    ref.add_auto_attribs({"TAG_A": "VAL-777"})

    layout.add_text("SKALA:", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (290.0, 36.0)})
    layout.add_text("1:100", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (325.0, 36.0)})
    layout.add_text(
        "ÉCHELLE:", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (290.0, 26.0)}
    )
    layout.add_text("1:50", height=3.0, dxfattribs={"layer": "TB-TEXT", "insert": (325.0, 26.0)})

    conv = _build_conventions(doc, tmp_path / "mixed_unicode_tb.dxf")
    by_label = _by_label(conv["title_block_fields"])
    assert set(by_label) == {"TAG_A", "SKALA", "ÉCHELLE"}

    assert by_label["TAG_A"]["kind"] == "attribute"
    assert by_label["TAG_A"]["block"] == "TB_MAIN"
    assert by_label["TAG_A"]["layouts"] == ["Sheet-1"]
    assert by_label["TAG_A"]["empty"] is False
    assert by_label["TAG_A"]["prompt"] == "Tag A"
    _assert_anchor(by_label["TAG_A"]["anchor"])

    for label in ("SKALA", "ÉCHELLE"):
        entry = by_label[label]
        assert entry["kind"] == "text_pair"
        assert entry["layouts"] == ["Sheet-1"]
        assert entry["empty"] is False
        _assert_anchor(entry["anchor"])

    _assert_no_values_leaked(conv, ["VAL-777", "1:100", "1:50"])


def test_drawing_without_title_block_returns_empty_list(fixtures_dir: Path) -> None:
    for name in ("plan_cm_v1.dxf", "blocks_attribs.dxf"):
        path = fixtures_dir / name
        doc = ezdxf.readfile(path)
        info = drawing_info.build_info(
            Loaded(doc=doc, source=path, dxf_path=path), conventions=True
        )
        assert info["conventions"]["title_block_fields"] == []


def test_cyclic_nested_blocks_do_not_loop(tmp_path: Path) -> None:
    doc, layouts = _new_a3_doc(("Sheet-1",))
    blk_a = doc.blocks.new("CYC_A")
    blk_b = doc.blocks.new("CYC_B")
    blk_b.add_attdef(
        "TAG_B",
        (5.0, 5.0),
        text="VAL_B",
        dxfattribs={"prompt": "B tag", "height": 3.0, "layer": "TB-TEXT"},
    )
    blk_a.add_blockref("CYC_B", (0.0, 0.0), dxfattribs={"layer": "TB-FRAME"})
    blk_b.add_blockref("CYC_A", (0.0, 0.0), dxfattribs={"layer": "TB-FRAME"})
    layouts[0].add_blockref("CYC_A", (285.0, 10.0), dxfattribs={"layer": "TB-FRAME"})

    conv = _build_conventions(doc, tmp_path / "cyclic_tb.dxf")
    by_label = _by_label(conv["title_block_fields"])
    assert set(by_label) == {"TAG_B"}
    assert by_label["TAG_B"]["kind"] == "attribute"
    assert by_label["TAG_B"]["block"] == "CYC_B"
    assert by_label["TAG_B"]["prompt"] == "B tag"
    _assert_no_values_leaked(conv, ["VAL_B"])


def test_mtext_formatted_label_in_title_block(tmp_path: Path) -> None:
    doc, layouts = _new_a3_doc(("Sheet-1",))
    layout = layouts[0]
    layout.add_lwpolyline(OUTER_BORDER, close=True, dxfattribs={"layer": "TB-FRAME"})
    layout.add_lwpolyline(TB_BOX, close=True, dxfattribs={"layer": "TB-FRAME"})
    m_lbl = layout.add_mtext(r"{\fArial|b1;DRAWN:}", dxfattribs={"layer": "TB-TEXT"})
    m_lbl.dxf.char_height = 3.0
    m_lbl.set_location((288.0, 42.0))
    m_val = layout.add_mtext(r"{\fArial|i1;C. Engineer}", dxfattribs={"layer": "TB-TEXT"})
    m_val.dxf.char_height = 3.5
    m_val.set_location((318.0, 42.0))

    conv = _build_conventions(doc, tmp_path / "mtext_tb.dxf")
    by_label = _by_label(conv["title_block_fields"])
    assert set(by_label) == {"DRAWN"}
    assert by_label["DRAWN"]["kind"] == "text_pair"
    assert by_label["DRAWN"]["empty"] is False
    _assert_no_values_leaked(conv, ["C. Engineer"])
