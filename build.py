#!/usr/bin/env python3
"""Build perceptually calibrated weight-tapered Kindle fonts and previews."""

from __future__ import annotations

import argparse
import copy
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from fontTools.feaLib.builder import addOpenTypeFeatures
from fontTools.pens.areaPen import AreaPen
from fontTools.pens.boundsPen import BoundsPen
from fontTools.subset import Options as SubsetOptions
from fontTools.subset import Subsetter
from fontTools.ttLib import TTFont
from fontTools.ttLib.scaleUpem import scale_upem
from fontTools.ttLib.tables import otTables
from fontTools.varLib.instancer import instantiateVariableFont

REPO_ROOT = Path(__file__).resolve().parent
FONTS_DIR = REPO_ROOT / "fonts"
PREVIEWS_DIR = REPO_ROOT / "previews"

TIER_SUFFIXES = (".t1", ".t2", ".t3")
MAX_FORMAT1_PAIRS_PER_SUBTABLE = 10000

# Perceptual ink-density progression across the contrast span from Base to T3.
# Convex spacing keeps T2 strong enough to anchor 2-letter words on 300-ppi e-ink
# while keeping T1 gentle on 1-letter words and smooth into the regular tail.
TAPER_FRACTIONS = (0.33, 0.68, 1.00)

# English lowercase letter frequencies used to measure true page ink density.
LETTER_FREQ: dict[str, float] = {
    "e": 12.7, "t": 9.1, "a": 8.2, "o": 7.5, "i": 7.0, "n": 6.7, "s": 6.3,
    "h": 6.1, "r": 6.0, "d": 4.3, "l": 4.0, "c": 2.8, "u": 2.8, "m": 2.4,
    "w": 2.4, "f": 2.2, "g": 2.0, "y": 2.0, "p": 1.9, "b": 1.5, "v": 1.0,
    "k": 0.8, "j": 0.15, "x": 0.15, "q": 0.10, "z": 0.07,
}
PROBE_UNICODES = [ord(c) for c in "abcdefghijklmnopqrstuvwxyzH"]

PREVIEW_PASSAGE_HTML = (
    "Toward the harbor, a thin fog drifted across the stone breakwater while "
    "the lanterns along the pier burned low. &ldquo;It&rsquo;s a quiet night "
    "for reading,&rdquo; she murmured&mdash;turning a well-worn page beneath "
    "the warm lamp. She couldn&rsquo;t quite recall why the old "
    "cartographer&rsquo;s <em>half-remembered constellations</em> had always "
    "held such unmistakable gravity, yet the words carried her effortlessly "
    "into the stillness."
)


@dataclass(frozen=True)
class FamilySpec:
    slug: str
    family_name: str
    folder_name: str
    ofl_dir: str
    style_note: str
    base_weight: float
    target_contrast_ratio: float
    max_weight_param: float
    optical_scale: float = 1.0
    preview_size_px: float = 21.0
    pin_width: float | None = 100.0
    pin_opsz: float | None = 13.0


# Each family is calibrated in measured ink-density space rather than raw CSS
# weight numbers so all five typefaces share consistent page color, optical size,
# and fixation anchor strength on reflective 300-ppi e-ink screens.
FAMILIES: tuple[FamilySpec, ...] = (
    FamilySpec(
        slug="taper-baskervville",
        family_name="Taper Baskervville",
        folder_name="TaperBaskervville",
        ofl_dir="baskervville",
        style_note="Transitional Serif",
        base_weight=400.0,
        target_contrast_ratio=1.98,
        max_weight_param=810.0,
        optical_scale=1.00,
        preview_size_px=21.5,
    ),
    FamilySpec(
        slug="taper-cormorant-garamond",
        family_name="Taper Cormorant Garamond",
        folder_name="TaperCormorantGaramond",
        ofl_dir="cormorantgaramond",
        style_note="Old-Style Serif",
        base_weight=390.0,
        target_contrast_ratio=1.98,
        max_weight_param=1000.0,
        optical_scale=1.16,
        preview_size_px=21.5,
    ),
    FamilySpec(
        slug="taper-montserrat",
        family_name="Taper Montserrat",
        folder_name="TaperMontserrat",
        ofl_dir="montserrat",
        style_note="Geometric Sans",
        base_weight=395.0,
        target_contrast_ratio=2.00,
        max_weight_param=900.0,
        optical_scale=1.00,
        preview_size_px=19.5,
    ),
    FamilySpec(
        slug="taper-playfair-display",
        family_name="Taper Playfair Display",
        folder_name="TaperPlayfairDisplay",
        ofl_dir="playfairdisplay",
        style_note="High-Contrast Serif",
        base_weight=400.0,
        target_contrast_ratio=1.84,
        max_weight_param=955.0,
        optical_scale=1.00,
        preview_size_px=20.5,
    ),
    FamilySpec(
        slug="taper-saira",
        family_name="Taper Saira",
        folder_name="TaperSaira",
        ofl_dir="saira",
        style_note="Architectural Sans",
        base_weight=340.0,
        target_contrast_ratio=2.00,
        max_weight_param=900.0,
        optical_scale=1.00,
        preview_size_px=20.5,
        pin_width=100.0,
    ),
)


def subset_unicode_set() -> list[int]:
    """Return codepoints for Basic Latin, Latin-1, Latin Ext-A, and book punctuation."""
    cps: list[int] = []
    cps.extend(range(0x0020, 0x007F))  # Basic Latin
    cps.extend(range(0x00A0, 0x0180))  # Latin-1 Supplement + Latin Extended-A
    cps.extend([0x0192, 0x02C6, 0x02DC, 0x1E9E])  # Common Latin extras
    cps.extend(range(0x0300, 0x0370))  # Combining diacritical marks
    cps.extend(range(0x2000, 0x2070))  # General punctuation (dashes, curly quotes, ellipsis)
    cps.extend([0x20AC, 0x2122, 0x2212, 0x2215, 0x2219])  # Currency & typographic symbols
    return sorted(set(cps))


SUBSET_UNICODES = subset_unicode_set()


def _ssl_context() -> ssl.SSLContext | None:
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return None


def _http_get_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "taper-fonts-builder/1.0"})
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=60) as resp:
            return resp.read()
    except (urllib.error.URLError, ssl.SSLError):
        curl = shutil.which("curl")
        if not curl:
            raise
        proc = subprocess.run(
            [curl, "-fsSL", "-H", "User-Agent: taper-fonts-builder/1.0", url],
            check=True,
            capture_output=True,
        )
        return proc.stdout


def download_family_sources(spec: FamilySpec, src_root: Path) -> tuple[Path, Path, Path]:
    """Ensure Regular VF, Italic VF, and OFL.txt exist under src_root/<ofl_dir>."""
    fam_dir = src_root / spec.ofl_dir
    fam_dir.mkdir(parents=True, exist_ok=True)

    existing_ttfs = sorted(fam_dir.glob("*.ttf"))
    ofl_path = fam_dir / "OFL.txt"

    def _split_reg_ital(paths: list[Path]) -> tuple[Path | None, Path | None]:
        reg = next((p for p in paths if "Italic" not in p.name), None)
        ital = next((p for p in paths if "Italic" in p.name), None)
        return reg, ital

    reg_path, ital_path = _split_reg_ital(existing_ttfs)
    if reg_path and ital_path and ofl_path.exists():
        return reg_path, ital_path, ofl_path

    api_url = f"https://api.github.com/repos/google/fonts/contents/ofl/{spec.ofl_dir}"
    entries = json.loads(_http_get_bytes(api_url).decode("utf-8"))

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name", "")
        dl_url = entry.get("download_url")
        if not dl_url:
            continue
        if name == "OFL.txt" or (name.endswith(".ttf") and "[" in name):
            dst = fam_dir / name
            if not dst.exists():
                print(f"  Downloading {spec.ofl_dir}/{name}")
                dst.write_bytes(_http_get_bytes(dl_url))

    existing_ttfs = sorted(fam_dir.glob("*.ttf"))
    reg_path, ital_path = _split_reg_ital(existing_ttfs)
    if not (reg_path and ital_path and ofl_path.exists()):
        raise RuntimeError(
            f"Missing required files for {spec.family_name} in {fam_dir}"
        )
    return reg_path, ital_path, ofl_path


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def non_weight_axis_coords(font: TTFont, spec: FamilySpec) -> dict[str, float]:
    """Return clamped non-weight fvar axis coordinates (wdth, opsz, etc.)."""
    axes = {a.axisTag: a for a in font["fvar"].axes}
    coords: dict[str, float] = {}
    if "wdth" in axes and spec.pin_width is not None:
        a = axes["wdth"]
        coords["wdth"] = clamp(float(spec.pin_width), a.minValue, a.maxValue)
    if "opsz" in axes and spec.pin_opsz is not None:
        a = axes["opsz"]
        coords["opsz"] = clamp(float(spec.pin_opsz), a.minValue, a.maxValue)
    for tag, a in axes.items():
        if tag != "wght" and tag not in coords:
            coords[tag] = a.defaultValue
    return coords


def measure_ink_density(font: TTFont) -> float:
    """Measure frequency-weighted lowercase ink area per (advance * xHeight)."""
    gs = font.getGlyphSet()
    cmap = font.getBestCmap() or {}
    bp_x = BoundsPen(gs)
    gs[cmap[ord("x")]].draw(bp_x)
    x_height = bp_x.bounds[3] - bp_x.bounds[1]

    total_area = 0.0
    total_adv = 0.0
    for ch, freq in LETTER_FREQ.items():
        gname = cmap[ord(ch)]
        ap = AreaPen(gs)
        gs[gname].draw(ap)
        total_area += freq * abs(ap.value)
        total_adv += freq * font["hmtx"].metrics[gname][0]

    return total_area / (total_adv * x_height)


def extrapolate_linear_master(
    f_min: TTFont, f_max: TTFont, scale: float
) -> TTFont:
    """Extrapolate outlines and metrics linearly past fvar maxValue using min->max delta."""
    out = copy.deepcopy(f_max)
    glyf_min = f_min["glyf"]
    glyf_out = out["glyf"]
    hmtx_min = f_min["hmtx"].metrics
    hmtx_max = f_max["hmtx"].metrics
    hmtx_out = out["hmtx"].metrics

    for gname in f_min.getGlyphOrder():
        g0 = glyf_min[gname]
        g1 = glyf_out[gname]
        if (
            g0.numberOfContours > 0
            and g1.numberOfContours == g0.numberOfContours
            and len(g0.coordinates) == len(g1.coordinates)
        ):
            for idx in range(len(g0.coordinates)):
                x0, y0 = g0.coordinates[idx]
                x1, y1 = g1.coordinates[idx]
                g1.coordinates[idx] = (
                    round(x0 + (x1 - x0) * scale),
                    round(y0 + (y1 - y0) * scale),
                )
            g1.recalcBounds(glyf_out)
        elif (
            g0.isComposite()
            and g1.isComposite()
            and len(g0.components) == len(g1.components)
        ):
            for c0, c1 in zip(g0.components, g1.components):
                if hasattr(c0, "x") and hasattr(c1, "x"):
                    c1.x = round(c0.x + (c1.x - c0.x) * scale)
                    c1.y = round(c0.y + (c1.y - c0.y) * scale)
            g1.recalcBounds(glyf_out)

        adv0, lsb0 = hmtx_min[gname]
        adv1, lsb1 = hmtx_max[gname]
        hmtx_out[gname] = (
            round(adv0 + (adv1 - adv0) * scale),
            round(lsb0 + (lsb1 - lsb0) * scale),
        )

    return out


def _make_probe_vf_bytes(vf_path: Path) -> bytes:
    """Build a compact 27-glyph variable font in memory for fast blackness solving."""
    font = TTFont(vf_path)
    opts = SubsetOptions()
    opts.layout_features = []
    opts.glyph_names = True
    opts.drop_tables += ["STAT", "DSIG", "GSUB", "GPOS", "GDEF", "vmtx", "vhea"]
    subsetter = Subsetter(options=opts)
    subsetter.populate(unicodes=PROBE_UNICODES)
    subsetter.subset(font)
    buf = io.BytesIO()
    font.save(buf)
    return buf.getvalue()


def solve_calibrated_weights(
    vf_path: Path, spec: FamilySpec
) -> tuple[list[float], list[float]]:
    """Solve (Base, T1, T2, T3) weight coordinates matching target perceptual ink ratios."""
    probe_bytes = _make_probe_vf_bytes(vf_path)
    probe_meta = TTFont(io.BytesIO(probe_bytes))
    w_axis = next(a for a in probe_meta["fvar"].axes if a.axisTag == "wght")
    base_coords = non_weight_axis_coords(probe_meta, spec)

    f_min = TTFont(io.BytesIO(probe_bytes))
    f_max = TTFont(io.BytesIO(probe_bytes))
    instantiateVariableFont(f_min, dict(base_coords, wght=w_axis.minValue), inplace=True)
    instantiateVariableFont(f_max, dict(base_coords, wght=w_axis.maxValue), inplace=True)

    def eval_ink(w_param: float) -> float:
        if w_param <= w_axis.maxValue:
            ft = TTFont(io.BytesIO(probe_bytes))
            w_clamped = clamp(w_param, w_axis.minValue, w_axis.maxValue)
            instantiateVariableFont(ft, dict(base_coords, wght=w_clamped), inplace=True)
            return measure_ink_density(ft)
        scale = (w_param - w_axis.minValue) / (w_axis.maxValue - w_axis.minValue)
        return measure_ink_density(extrapolate_linear_master(f_min, f_max, scale))

    base_w = clamp(spec.base_weight, w_axis.minValue, w_axis.maxValue)
    max_p = max(base_w, spec.max_weight_param)
    base_ink = eval_ink(base_w)
    max_ink = eval_ink(max_p)
    target_t3_ink = min(base_ink * spec.target_contrast_ratio, max_ink)

    def solve_for_ink(target_ink: float) -> float:
        lo, hi = base_w, max_p
        for _ in range(16):
            mid = 0.5 * (lo + hi)
            if eval_ink(mid) < target_ink:
                lo = mid
            else:
                hi = mid
        return round(0.5 * (lo + hi), 1)

    weights = [base_w] + [
        solve_for_ink(base_ink + (target_t3_ink - base_ink) * frac)
        for frac in TAPER_FRACTIONS
    ]
    ratios = [round(eval_ink(w) / base_ink, 2) for w in weights]
    return weights, ratios


def subset_static_font(font: TTFont, layout_features: list[str]) -> TTFont:
    """Subset a static font instance to Basic Latin, Latin-1, Latin Ext-A, and punctuation."""
    opts = SubsetOptions()
    opts.layout_features = layout_features
    opts.glyph_names = True
    opts.legacy_kern = False
    opts.name_IDs = ["*"]
    opts.notdef_outline = True
    opts.drop_tables += ["STAT", "DSIG", "vmtx", "vhea"]

    subsetter = Subsetter(options=opts)
    subsetter.populate(unicodes=SUBSET_UNICODES)
    subsetter.subset(font)
    return font


def instantiate_and_subset_weights(
    vf_path: Path,
    spec: FamilySpec,
    weights: list[float],
    layout_features: list[str],
) -> list[TTFont]:
    """Instantiate and subset one or more weight parameters (interpolated or extrapolated)."""
    probe = TTFont(vf_path)
    w_axis = next(a for a in probe["fvar"].axes if a.axisTag == "wght")
    base_coords = non_weight_axis_coords(probe, spec)

    extremes: tuple[TTFont, TTFont] | None = None
    if any(w > w_axis.maxValue for w in weights):
        f_min = TTFont(vf_path)
        f_max = TTFont(vf_path)
        instantiateVariableFont(f_min, dict(base_coords, wght=w_axis.minValue), inplace=True)
        instantiateVariableFont(f_max, dict(base_coords, wght=w_axis.maxValue), inplace=True)
        subset_static_font(f_min, layout_features)
        subset_static_font(f_max, layout_features)
        extremes = (f_min, f_max)

    results: list[TTFont] = []
    for w in weights:
        if w > w_axis.maxValue and extremes is not None:
            scale = (w - w_axis.minValue) / (w_axis.maxValue - w_axis.minValue)
            font = extrapolate_linear_master(extremes[0], extremes[1], scale)
        else:
            font = TTFont(vf_path)
            w_clamped = clamp(w, w_axis.minValue, w_axis.maxValue)
            instantiateVariableFont(font, dict(base_coords, wght=w_clamped), inplace=True)
            subset_static_font(font, layout_features)
        results.append(font)
    return results


def apply_optical_scale(font: TTFont, factor: float) -> None:
    """Scale outlines, advances, GPOS kerning, and metrics cleanly while preserving UPEM."""
    if abs(factor - 1.0) < 1e-4:
        return
    orig_upem = font["head"].unitsPerEm
    scale_upem(font, round(orig_upem * factor))
    font["head"].unitsPerEm = orig_upem


def ensure_safe_win_bounds(font: TTFont) -> None:
    """Ensure OS/2 Win clipping bounds encompass all glyph contours."""
    glyf = font["glyf"]
    max_y = font["OS/2"].usWinAscent
    min_y = -font["OS/2"].usWinDescent
    for gname in font.getGlyphOrder():
        g = glyf[gname]
        g.recalcBounds(glyf)
        if g.numberOfContours != 0:
            max_y = max(max_y, g.yMax)
            min_y = min(min_y, g.yMin)
    font["OS/2"].usWinAscent = max(font["OS/2"].usWinAscent, int(max_y))
    font["OS/2"].usWinDescent = max(font["OS/2"].usWinDescent, int(abs(min_y)))


def collect_letter_glyphs(
    base_font: TTFont, tier_fonts: list[TTFont]
) -> list[str]:
    """Return sorted unique glyph names for alphabetic Latin letters present in all tiers."""
    cmap = base_font.getBestCmap() or {}
    tier_glyph_sets = [set(f.getGlyphOrder()) for f in tier_fonts]
    seen: set[str] = set()
    letters: list[str] = []

    for cp in sorted(cmap):
        cat = unicodedata.category(chr(cp))
        if cat not in ("Lu", "Ll", "Lt"):
            continue
        gname = cmap[cp]
        if gname in seen:
            continue
        if all(gname in gs for gs in tier_glyph_sets):
            seen.add(gname)
            letters.append(gname)

    return letters


def embed_tier_glyphs(
    base_font: TTFont,
    tier_fonts: list[tuple[str, TTFont]],
    letter_glyphs: list[str],
) -> None:
    """Copy letter outlines, components, metrics, and GDEF classes from each tier into base_font."""
    glyph_order = list(base_font.getGlyphOrder())
    existing_glyphs = set(glyph_order)
    base_glyf = base_font["glyf"]
    base_hmtx = base_font["hmtx"].metrics
    base_gdef_classes = (
        base_font["GDEF"].table.GlyphClassDef.classDefs
        if "GDEF" in base_font and base_font["GDEF"].table.GlyphClassDef
        else None
    )

    def copy_recursive(src_font: TTFont, src_gname: str, suffix: str) -> str:
        dst_gname = f"{src_gname}{suffix}"
        if dst_gname in existing_glyphs:
            return dst_gname

        glyph = copy.deepcopy(src_font["glyf"][src_gname])
        if glyph.isComposite():
            for comp in glyph.components:
                comp.glyphName = copy_recursive(src_font, comp.glyphName, suffix)

        base_glyf[dst_gname] = glyph
        base_hmtx[dst_gname] = src_font["hmtx"].metrics[src_gname]
        glyph_order.append(dst_gname)
        existing_glyphs.add(dst_gname)

        if base_gdef_classes is not None:
            src_gdef = (
                src_font["GDEF"].table.GlyphClassDef.classDefs
                if "GDEF" in src_font and src_font["GDEF"].table.GlyphClassDef
                else {}
            )
            base_gdef_classes[dst_gname] = src_gdef.get(src_gname, 1)

        return dst_gname

    for suffix, tier_font in tier_fonts:
        for gname in letter_glyphs:
            copy_recursive(tier_font, gname, suffix)

        base_font["OS/2"].usWinAscent = max(
            base_font["OS/2"].usWinAscent, tier_font["OS/2"].usWinAscent
        )
        base_font["OS/2"].usWinDescent = max(
            base_font["OS/2"].usWinDescent, tier_font["OS/2"].usWinDescent
        )

    base_font.setGlyphOrder(glyph_order)


def build_taper_feature_code(base_font: TTFont, letter_glyphs: list[str]) -> str:
    """Generate OpenType feature code for smooth word-start weight tapering."""
    cmap = base_font.getBestCmap() or {}
    apos_glyphs: list[str] = []
    for cp in (0x0027, 0x2019):  # ASCII apostrophe and right single quotation mark
        g = cmap.get(cp)
        if g and g not in apos_glyphs:
            apos_glyphs.append(g)

    base_list = " ".join(letter_glyphs)
    t1_list = " ".join(f"{g}.t1" for g in letter_glyphs)
    t2_list = " ".join(f"{g}.t2" for g in letter_glyphs)
    t3_list = " ".join(f"{g}.t3" for g in letter_glyphs)

    lines = [
        "languagesystem DFLT dflt;",
        "languagesystem latn dflt;",
        "",
        f"@base = [{base_list}];",
        f"@t1 = [{t1_list}];",
        f"@t2 = [{t2_list}];",
        f"@t3 = [{t3_list}];",
        "@letter = [@base @t1 @t2 @t3];",
    ]
    if apos_glyphs:
        lines.append(f"@apos = [{' '.join(apos_glyphs)}];")

    lines.extend(
        [
            "",
            "lookup to_t1 {",
            "    sub @base by @t1;",
            "} to_t1;",
            "",
            "lookup to_t2 {",
            "    sub @base by @t2;",
            "} to_t2;",
            "",
            "lookup to_t3 {",
            "    sub @base by @t3;",
            "} to_t3;",
            "",
            "lookup taper_words {",
            "    lookupflag IgnoreMarks;",
            "    # Skip letters that are not at the start of a word",
            "    ignore sub @letter @base';",
            "",
            "    # 10+ letter words: T3 T3 T3 T2 T1 Base...",
            "    sub @base' lookup to_t3 @base' lookup to_t3 @base' lookup to_t3 "
            "@base' lookup to_t2 @base' lookup to_t1 @base @base @base @base @base;",
            "",
            "    # 6-9 letter words: T3 T3 T2 T1 Base...",
            "    sub @base' lookup to_t3 @base' lookup to_t3 "
            "@base' lookup to_t2 @base' lookup to_t1 @base @base;",
            "",
            "    # 5-letter words: T3 T2 T1 Base Base",
            "    sub @base' lookup to_t3 @base' lookup to_t2 "
            "@base' lookup to_t1 @base @base;",
            "",
            "    # 4-letter words: T3 T2 Base Base",
            "    sub @base' lookup to_t3 @base' lookup to_t2 @base @base;",
            "",
            "    # 3-letter words: T3 T1 Base",
            "    sub @base' lookup to_t3 @base' lookup to_t1 @base;",
            "",
        ]
    )

    if apos_glyphs:
        lines.extend(
            [
                "    # Keep 1-2 letter post-apostrophe contraction suffixes in Base weight",
                "    ignore sub @letter @apos @base';",
                "",
            ]
        )

    lines.extend(
        [
            "    # 2-letter words: T2 Base",
            "    sub @base' lookup to_t2 @base;",
            "",
            "    # 1-letter words: T1",
            "    sub @base' lookup to_t1;",
            "} taper_words;",
            "",
            "feature calt {",
            "    lookup taper_words;",
            "} calt;",
            "",
        ]
    )
    return "\n".join(lines)


def _expand_pairpos_format1(
    subtable: otTables.PairPos,
    letter_set: set[str],
    glyph_id: dict[str, int],
) -> list[otTables.PairPos]:
    """Extend a Format 1 PairPos subtable across .t1/.t2/.t3 and split if large."""
    expanded_entries: list[tuple[str, otTables.PairSet]] = []

    for first_glyph, pair_set in zip(subtable.Coverage.glyphs, subtable.PairSet):
        new_records: list[otTables.PairValueRecord] = []
        seen_second: set[str] = set()

        for pvr in pair_set.PairValueRecord:
            sec = pvr.SecondGlyph
            if sec not in seen_second:
                seen_second.add(sec)
                new_records.append(pvr)
            if sec in letter_set:
                for suffix in TIER_SUFFIXES:
                    sec_var = f"{sec}{suffix}"
                    if sec_var in glyph_id and sec_var not in seen_second:
                        seen_second.add(sec_var)
                        cloned = copy.deepcopy(pvr)
                        cloned.SecondGlyph = sec_var
                        new_records.append(cloned)

        new_records.sort(key=lambda r: glyph_id[r.SecondGlyph])

        first_variants = [first_glyph]
        if first_glyph in letter_set:
            for suffix in TIER_SUFFIXES:
                fv = f"{first_glyph}{suffix}"
                if fv in glyph_id:
                    first_variants.append(fv)

        for fv in first_variants:
            ps = otTables.PairSet()
            ps.PairValueRecord = (
                new_records if fv == first_glyph else copy.deepcopy(new_records)
            )
            ps.PairValueCount = len(ps.PairValueRecord)
            expanded_entries.append((fv, ps))

    dedup: dict[str, otTables.PairSet] = {}
    for fg, ps in expanded_entries:
        if fg not in dedup:
            dedup[fg] = ps
    sorted_entries = sorted(dedup.items(), key=lambda item: glyph_id[item[0]])

    chunks: list[list[tuple[str, otTables.PairSet]]] = []
    current_chunk: list[tuple[str, otTables.PairSet]] = []
    current_pairs = 0
    for item in sorted_entries:
        pair_count = len(item[1].PairValueRecord)
        if current_chunk and current_pairs + pair_count > MAX_FORMAT1_PAIRS_PER_SUBTABLE:
            chunks.append(current_chunk)
            current_chunk = []
            current_pairs = 0
        current_chunk.append(item)
        current_pairs += pair_count
    if current_chunk:
        chunks.append(current_chunk)

    out_subtables: list[otTables.PairPos] = []
    for chunk in chunks:
        st = otTables.PairPos()
        st.Format = 1
        st.ValueFormat1 = subtable.ValueFormat1
        st.ValueFormat2 = subtable.ValueFormat2
        st.Coverage = otTables.Coverage()
        st.Coverage.glyphs = [fg for fg, _ in chunk]
        st.PairSet = [ps for _, ps in chunk]
        st.PairSetCount = len(st.PairSet)
        out_subtables.append(st)

    return out_subtables


def _expand_pairpos_format2(
    subtable: otTables.PairPos,
    letter_set: set[str],
    glyph_id: dict[str, int],
) -> None:
    """Extend a Format 2 class-based PairPos subtable across .t1/.t2/.t3 in place."""
    cov_glyphs = list(subtable.Coverage.glyphs)
    cov_set = set(cov_glyphs)
    for g in list(cov_glyphs):
        if g in letter_set:
            for suffix in TIER_SUFFIXES:
                gv = f"{g}{suffix}"
                if gv in glyph_id and gv not in cov_set:
                    cov_set.add(gv)
                    cov_glyphs.append(gv)
    cov_glyphs.sort(key=lambda g: glyph_id[g])
    subtable.Coverage.glyphs = cov_glyphs

    for class_def in (subtable.ClassDef1, subtable.ClassDef2):
        if not class_def or not class_def.classDefs:
            continue
        for g, cls in list(class_def.classDefs.items()):
            if g in letter_set:
                for suffix in TIER_SUFFIXES:
                    gv = f"{g}{suffix}"
                    if gv in glyph_id:
                        class_def.classDefs[gv] = cls


def extend_gpos_kerning(font: TTFont, letter_glyphs: list[str]) -> None:
    """Extend all GPOS PairPos lookups (Format 1, Format 2, and Extension) to taper glyphs."""
    if "GPOS" not in font or not font["GPOS"].table.LookupList:
        return

    letter_set = set(letter_glyphs)
    glyph_id = {g: i for i, g in enumerate(font.getGlyphOrder())}

    for lookup in font["GPOS"].table.LookupList.Lookup:
        is_pair = lookup.LookupType == 2
        is_ext_pair = lookup.LookupType == 9 and any(
            getattr(st, "ExtensionLookupType", None) == 2 for st in lookup.SubTable
        )
        if not (is_pair or is_ext_pair):
            continue

        new_subtables = []
        for st in lookup.SubTable:
            real_st = st.ExtSubTable if is_ext_pair else st
            if real_st.Format == 1:
                expanded = _expand_pairpos_format1(real_st, letter_set, glyph_id)
                if is_ext_pair:
                    for est in expanded:
                        ext = otTables.ExtensionPos()
                        ext.Format = 1
                        ext.ExtensionLookupType = 2
                        ext.ExtSubTable = est
                        new_subtables.append(ext)
                else:
                    new_subtables.extend(expanded)
            elif real_st.Format == 2:
                _expand_pairpos_format2(real_st, letter_set, glyph_id)
                new_subtables.append(st)
            else:
                new_subtables.append(st)

        lookup.SubTable = new_subtables
        lookup.SubTableCount = len(new_subtables)


def set_kindle_metadata(
    font: TTFont,
    family_name: str,
    ps_prefix: str,
    subfamily: str,
    is_bold: bool,
    is_italic: bool,
) -> None:
    """Configure name, OS/2, head, and post tables for clean 4-style Kindle grouping."""
    ps_style = subfamily.replace(" ", "")
    ps_name = f"{ps_prefix}-{ps_style}"
    full_name = f"{family_name} {subfamily}"
    version_str = "Version 2.000"
    unique_id = f"2.000;TAPR;{ps_name}"

    name_table = font["name"]
    preserved_ids = (0, 8, 9, 11, 12, 13, 14)
    preserved: dict[int, str] = {}
    for nid in preserved_ids:
        rec = name_table.getName(nid, 3, 1, 0x0409) or name_table.getName(nid, 1, 0, 0)
        if rec is not None:
            preserved[nid] = rec.toUnicode()

    name_table.names = []
    for nid, text in preserved.items():
        name_table.setName(text, nid, 3, 1, 0x0409)

    name_records = {
        1: family_name,
        2: subfamily,
        3: unique_id,
        4: full_name,
        5: version_str,
        6: ps_name,
        16: family_name,
        17: subfamily,
    }
    for nid, text in name_records.items():
        name_table.setName(text, nid, 3, 1, 0x0409)

    os2 = font["OS/2"]
    os2.usWeightClass = 700 if is_bold else 400
    os2.usWidthClass = 5
    keep_mask = 0x0080 | 0x0100
    fs = os2.fsSelection & keep_mask
    if is_bold:
        fs |= 0x0020
    if is_italic:
        fs |= 0x0001
    if not is_bold and not is_italic:
        fs |= 0x0040
    os2.fsSelection = fs

    mac_style = 0
    if is_bold:
        mac_style |= 0x0001
    if is_italic:
        mac_style |= 0x0002
    font["head"].macStyle = mac_style

    font["post"].formatType = 2.0
    if not is_italic:
        font["post"].italicAngle = 0.0


def build_taper_style(
    vf_path: Path,
    spec: FamilySpec,
    weights: list[float],
    subfamily: str,
    is_italic: bool,
    out_path: Path,
) -> None:
    """Build a single perceptually calibrated Regular or Italic .ttf."""
    features = ["kern", "mark", "mkmk"]
    base_font, t1_font, t2_font, t3_font = instantiate_and_subset_weights(
        vf_path, spec, weights, features
    )

    letter_glyphs = collect_letter_glyphs(base_font, [t1_font, t2_font, t3_font])
    embed_tier_glyphs(
        base_font,
        [(".t1", t1_font), (".t2", t2_font), (".t3", t3_font)],
        letter_glyphs,
    )

    fea_code = build_taper_feature_code(base_font, letter_glyphs)
    addOpenTypeFeatures(base_font, io.StringIO(fea_code), tables=["GSUB"])

    extend_gpos_kerning(base_font, letter_glyphs)
    apply_optical_scale(base_font, spec.optical_scale)
    ensure_safe_win_bounds(base_font)
    set_kindle_metadata(
        base_font,
        family_name=spec.family_name,
        ps_prefix=spec.folder_name,
        subfamily=subfamily,
        is_bold=False,
        is_italic=is_italic,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    base_font.save(out_path)


def build_bold_style(
    vf_path: Path,
    spec: FamilySpec,
    bold_weight: float,
    subfamily: str,
    is_italic: bool,
    out_path: Path,
) -> None:
    """Build a solid heavy static Bold or BoldItalic .ttf matching T3 anchor weight."""
    features = ["kern", "liga", "mark", "mkmk"]
    (font,) = instantiate_and_subset_weights(vf_path, spec, [bold_weight], features)
    apply_optical_scale(font, spec.optical_scale)
    ensure_safe_win_bounds(font)
    set_kindle_metadata(
        font,
        family_name=spec.family_name,
        ps_prefix=spec.folder_name,
        subfamily=subfamily,
        is_bold=True,
        is_italic=is_italic,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    font.save(out_path)


def build_family(spec: FamilySpec, src_root: Path) -> None:
    """Calibrate and build all 4 styles and copy OFL.txt for one font family."""
    print(f"Building {spec.family_name}...")
    reg_vf, ital_vf, ofl_src = download_family_sources(spec, src_root)
    out_dir = FONTS_DIR / spec.folder_name
    out_dir.mkdir(parents=True, exist_ok=True)

    reg_weights, reg_ratios = solve_calibrated_weights(reg_vf, spec)
    ital_weights, ital_ratios = solve_calibrated_weights(ital_vf, spec)
    print(f"  Calibrated Regular: weights={reg_weights} ink_ratios={reg_ratios}")
    print(f"  Calibrated Italic : weights={ital_weights} ink_ratios={ital_ratios}")

    styles = [
        ("Regular", False, False, reg_vf, reg_weights, f"{spec.folder_name}-Regular.ttf"),
        ("Italic", False, True, ital_vf, ital_weights, f"{spec.folder_name}-Italic.ttf"),
        ("Bold", True, False, reg_vf, [reg_weights[-1]], f"{spec.folder_name}-Bold.ttf"),
        ("Bold Italic", True, True, ital_vf, [ital_weights[-1]], f"{spec.folder_name}-BoldItalic.ttf"),
    ]

    for subfamily, is_bold, is_italic, vf_path, ws, filename in styles:
        dst = out_dir / filename
        if is_bold:
            build_bold_style(vf_path, spec, ws[0], subfamily, is_italic, dst)
        else:
            build_taper_style(vf_path, spec, ws, subfamily, is_italic, dst)
        size_kb = dst.stat().st_size / 1024
        print(f"  {filename}: {size_kb:.1f} KB")

    shutil.copyfile(ofl_src, out_dir / "OFL.txt")


def find_chrome_binary() -> str | None:
    """Locate a Chromium or Google Chrome executable for headless preview rendering."""
    candidates = [
        os.environ.get("CHROME_BIN"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def render_preview(spec: FamilySpec, chrome_bin: str, work_dir: Path) -> None:
    """Render a 2x high-DPI e-ink preview PNG card using headless Chrome."""
    font_dir = FONTS_DIR / spec.folder_name
    reg_uri = (font_dir / f"{spec.folder_name}-Regular.ttf").resolve().as_uri()
    ital_uri = (font_dir / f"{spec.folder_name}-Italic.ttf").resolve().as_uri()
    bold_uri = (font_dir / f"{spec.folder_name}-Bold.ttf").resolve().as_uri()
    bi_uri = (font_dir / f"{spec.folder_name}-BoldItalic.ttf").resolve().as_uri()

    card_w = 780
    card_h = 340

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  @font-face {{
    font-family: "PreviewFont";
    src: url("{reg_uri}") format("truetype");
    font-weight: 400;
    font-style: normal;
  }}
  @font-face {{
    font-family: "PreviewFont";
    src: url("{ital_uri}") format("truetype");
    font-weight: 400;
    font-style: italic;
  }}
  @font-face {{
    font-family: "PreviewFont";
    src: url("{bold_uri}") format("truetype");
    font-weight: 700;
    font-style: normal;
  }}
  @font-face {{
    font-family: "PreviewFont";
    src: url("{bi_uri}") format("truetype");
    font-weight: 700;
    font-style: italic;
  }}

  * {{
    box-sizing: border-box;
  }}
  html, body {{
    margin: 0;
    padding: 0;
    width: {card_w}px;
    height: {card_h}px;
    overflow: hidden;
    background: #f6f4ef;
    color: #1a1a1a;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }}
  .card {{
    width: {card_w}px;
    height: {card_h}px;
    padding: 34px 44px 36px 44px;
    border: 1px solid #ddd7cc;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }}
  .header {{
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    padding-bottom: 14px;
    border-bottom: 1px solid #e2ddd3;
    margin-bottom: 20px;
  }}
  .title {{
    font-family: "PreviewFont", serif;
    font-weight: 700;
    font-size: 20px;
    letter-spacing: 0.01em;
    color: #1a1a1a;
  }}
  .meta {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    font-size: 12px;
    font-weight: 500;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: #6b655c;
  }}
  .passage {{
    font-family: "PreviewFont", serif;
    font-weight: 400;
    font-size: {spec.preview_size_px}px;
    line-height: 1.58;
    font-feature-settings: "calt" 1, "kern" 1;
    font-kerning: normal;
    margin: 0;
    flex: 1;
    display: flex;
    align-items: center;
  }}
  .passage p {{
    margin: 0;
  }}
  .passage em {{
    font-style: italic;
    font-feature-settings: "calt" 1, "kern" 1;
  }}
</style>
</head>
<body>
  <div class="card">
    <div class="header">
      <div class="title">{spec.family_name}</div>
      <div class="meta">{spec.style_note}</div>
    </div>
    <div class="passage">
      <p>{PREVIEW_PASSAGE_HTML}</p>
    </div>
  </div>
</body>
</html>
"""

    html_path = work_dir / f"{spec.slug}.html"
    html_path.write_text(html, encoding="utf-8")

    PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)
    out_png = PREVIEWS_DIR / f"{spec.slug}.png"

    cmd = [
        chrome_bin,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--hide-scrollbars",
        "--force-device-scale-factor=2",
        f"--window-size={card_w},{card_h}",
        "--virtual-time-budget=2000",
        f"--screenshot={out_png}",
        html_path.resolve().as_uri(),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"  Rendered {out_png.name} ({out_png.stat().st_size / 1024:.1f} KB)")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build perceptually calibrated weight-tapered Kindle fonts and previews."
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=None,
        help="Optional directory with pre-downloaded Google Fonts sources.",
    )
    parser.add_argument(
        "--fonts-only",
        action="store_true",
        help="Only build font files; skip preview rendering.",
    )
    parser.add_argument(
        "--previews-only",
        action="store_true",
        help="Only render preview PNGs from existing built fonts.",
    )
    parser.add_argument(
        "--families",
        nargs="+",
        choices=[s.ofl_dir for s in FAMILIES],
        default=None,
        help="Build or render only selected families.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    selected = (
        [s for s in FAMILIES if s.ofl_dir in set(args.families)]
        if args.families
        else list(FAMILIES)
    )

    with tempfile.TemporaryDirectory(prefix="taper-fonts-") as tmp_str:
        tmp_dir = Path(tmp_str)
        src_root = args.source_dir if args.source_dir is not None else tmp_dir / "src"

        if not args.previews_only:
            for spec in selected:
                build_family(spec, src_root)

        if not args.fonts_only:
            chrome = find_chrome_binary()
            if chrome is None:
                print(
                    "Warning: Chrome/Chromium not found; skipping preview rendering.",
                    file=sys.stderr,
                )
            else:
                print("Rendering previews...")
                preview_tmp = tmp_dir / "html"
                preview_tmp.mkdir(parents=True, exist_ok=True)
                for spec in selected:
                    render_preview(spec, chrome, preview_tmp)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
