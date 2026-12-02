from __future__ import annotations

import http.client
import json
import logging
import math
import re
import urllib.error
import urllib.request
from typing import Dict, Iterable, Optional, Tuple

EASYEDA_SVGS_URL = "https://easyeda.com/api/products/{lcsc}/svgs"
EASYEDA_UNIT_TO_MM = 0.254  # EasyEDA SVG coordinates are in 10-mil units

_LCSC_CODE_RE = re.compile(r"^C\d+$", re.IGNORECASE)
_PAD_TAG_RE = re.compile(r'<g\b[^>]*c_partid="part_pad"[^>]*>')
_ORIGIN_RE = re.compile(r'c_origin="([-\d.]+),([-\d.]+)"')
_NUMBER_RE = re.compile(r'number="([^"]*)"')

# Two-pad passive footprints that are rotationally symmetric and do not need an API lookup.
_SYMMETRIC_TWO_PAD_RE = re.compile(
    r"^(?:R|C|L|FB)_(?:0201|0402|0603|0805|1206|1210|1812|2010|2512)(?:_|$)",
    re.IGNORECASE,
)


def normalize_lcsc_code(value: Optional[str]) -> Optional[str]:
    """Return canonical uppercase LCSC part code (e.g. 'C1849471') or None."""
    if not value:
        return None
    code = str(value).strip().upper()
    return code if _LCSC_CODE_RE.match(code) else None


def should_query_easyeda(footprint_name: str, pad_count: int) -> bool:
    """Skip network lookup for obvious symmetric two-pad passives (R/C/L/FB chips)."""
    if pad_count < 2:
        return False
    if pad_count == 2:
        short_name = footprint_name.split(":")[-1]
        if _SYMMETRIC_TWO_PAD_RE.match(short_name):
            return False
    return True


def _build_unique_centered_pads(
    raw: Iterable[Tuple[str, float, float]],
    invert_y: bool = False,
) -> Dict[str, Tuple[float, float]]:
    """Center coordinates on overall pad bbox and retain uniquely numbered pads."""
    raw_list = list(raw)
    if not raw_list:
        return {}

    xs = [p[1] for p in raw_list]
    ys = [p[2] for p in raw_list]
    cx = (min(xs) + max(xs)) / 2.0
    cy = (min(ys) + max(ys)) / 2.0

    counts: Dict[str, int] = {}
    for pad_num, _, _ in raw_list:
        if pad_num:
            counts[pad_num] = counts.get(pad_num, 0) + 1

    pads: Dict[str, Tuple[float, float]] = {}
    for pad_num, x_mm, y_mm in raw_list:
        # Exclude duplicate pad numbers (e.g. multiple shield tabs all named "11")
        # whose listing order may differ between KiCad and EasyEDA.
        if pad_num and counts.get(pad_num) == 1:
            py = -(y_mm - cy) if invert_y else (y_mm - cy)
            pads[pad_num] = (x_mm - cx, py)
    return pads


def parse_easyeda_svg_pads(svg_text: str) -> Dict[str, Tuple[float, float]]:
    """Extract centered Y-up pad coordinates (in mm) from an EasyEDA footprint SVG."""
    raw = []
    for match in _PAD_TAG_RE.finditer(svg_text):
        tag = match.group(0)
        origin_match = _ORIGIN_RE.search(tag)
        number_match = _NUMBER_RE.search(tag)
        if not origin_match or not number_match:
            continue
        pad_num = number_match.group(1).strip()
        try:
            x_mm = float(origin_match.group(1)) * EASYEDA_UNIT_TO_MM
            y_mm = float(origin_match.group(2)) * EASYEDA_UNIT_TO_MM
        except ValueError:
            return {}
        if not (math.isfinite(x_mm) and math.isfinite(y_mm)):
            return {}
        raw.append((pad_num, x_mm, y_mm))

    # EasyEDA SVG is Y-down; convert to Y-up to match standard CCW rotation math.
    return _build_unique_centered_pads(raw, invert_y=True)


def extract_kicad_footprint_pads(
    footprint,
    physical_layer: str,
    kicad_rotation_deg: float,
) -> Dict[str, Tuple[float, float]]:
    """Extract unrotated, top-view Y-up pad coordinates (in mm) from a pcbnew FOOTPRINT.

    ``physical_layer`` must come from ``footprint.GetLayer()`` (not ``FT Layer Override``)
    so bottom-side mirroring accurately reflects the physical KiCad pad coordinates.
    """
    anchor = footprint.GetPosition()
    ax = float(anchor[0]) / 1000000.0
    ay = float(anchor[1]) / 1000000.0

    # Undo board placement rotation (and bottom-side mirror) to recover the 0-deg library frame.
    # For bottom parts, JLCPCB's top-view angle is (180 - kicad_rotation_deg), followed by X-mirror
    # to reach board top-view coordinates; invert that transform here.
    is_bottom = physical_layer == "bottom"
    unrot_deg = -(180.0 - kicad_rotation_deg) if is_bottom else -kicad_rotation_deg
    rad = math.radians(unrot_deg)
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)

    raw = []
    for pad in footprint.Pads():
        pos = pad.GetPosition()
        dx = float(pos[0]) / 1000000.0 - ax
        dy = -(float(pos[1]) / 1000000.0 - ay)  # KiCad board Y-down -> Y-up
        if is_bottom:
            dx = -dx
        lx = dx * cos_a - dy * sin_a
        ly = dx * sin_a + dy * cos_a
        raw.append((str(pad.GetNumber()).strip(), lx, ly))

    return _build_unique_centered_pads(raw, invert_y=False)


def _median(values) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def solve_rotation_offset(
    kicad_pads: Dict[str, Tuple[float, float]],
    easyeda_pads: Dict[str, Tuple[float, float]],
    candidate_angles: Iterable[float] = (0.0, 90.0, 180.0, 270.0),
) -> Optional[float]:
    """Find the CCW rotation offset (in degrees) aligning EasyEDA pads onto KiCad pads.

    Uses median translation + inlier RMSE across shared uniquely numbered pads so a single
    differently numbered mechanical/detect pin on a connector does not break alignment.
    Returns one of ``candidate_angles`` if the fit is tight and unambiguous, or ``None``.
    """
    common = sorted(set(kicad_pads.keys()) & set(easyeda_pads.keys()))
    if len(common) < 2:
        return None
    min_count = min(len(kicad_pads), len(easyeda_pads))
    max_count = max(len(kicad_pads), len(easyeda_pads))
    if len(common) < math.ceil(0.6 * min_count) or len(common) < math.ceil(0.5 * max_count):
        return None

    kxs = [kicad_pads[p][0] for p in common]
    kys = [kicad_pads[p][1] for p in common]
    span = max(max(kxs) - min(kxs), max(kys) - min(kys))
    if span < 0.2:
        return None

    max_allowed_err = max(0.35, 0.15 * span)
    min_inliers = max(2, math.ceil(0.8 * len(common)))

    scores = []
    for deg in candidate_angles:
        rad = math.radians(deg)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        deltas = []
        for pin in common:
            ex, ey = easyeda_pads[pin]
            kx, ky = kicad_pads[pin]
            rx = ex * cos_a - ey * sin_a
            ry = ex * sin_a + ey * cos_a
            deltas.append((kx - rx, ky - ry))

        # Median translation aligns the inlier pad cloud even if 1 mechanical/detect pin differs.
        tx = _median([d[0] for d in deltas])
        ty = _median([d[1] for d in deltas])
        errs = sorted(math.hypot(dx - tx, dy - ty) for dx, dy in deltas)
        inlier_errs = errs[:min_inliers]
        inlier_rmse = math.sqrt(sum(e * e for e in inlier_errs) / len(inlier_errs))
        inlier_count = sum(1 for e in errs if e <= max_allowed_err)
        scores.append((inlier_rmse, -inlier_count, float(deg % 360.0)))

    scores.sort(key=lambda item: (item[0], item[1]))
    best_rmse, neg_best_inliers, best_deg = scores[0]
    second_rmse = scores[1][0] if len(scores) > 1 else float("inf")

    min_separation = max(0.5, 2.0 * best_rmse)
    if (
        -neg_best_inliers >= min_inliers
        and best_rmse <= max_allowed_err
        and second_rmse >= min_separation
    ):
        return best_deg
    return None


class EasyEDARotationResolver:
    """Resolves per-LCSC-part JLCPCB rotation offsets from EasyEDA footprint SVGs."""

    def __init__(self, timeout_sec: float = 5.0, fetcher=None):
        self.timeout_sec = timeout_sec
        self._fetcher = fetcher or self._fetch_svgs
        self._svg_pad_cache: Dict[str, Optional[Dict[str, Tuple[float, float]]]] = {}

    def _fetch_svgs(self, lcsc_code: str) -> Optional[str]:
        url = EASYEDA_SVGS_URL.format(lcsc=lcsc_code)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; KiCad-Fabrication-Toolkit)",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw_bytes = resp.read()
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
        ) as exc:
            logging.debug("EasyEDA lookup failed for %s: %s", lcsc_code, exc)
            return None

        if not isinstance(payload, dict):
            return None
        results = payload.get("result")
        if not isinstance(results, list) or not results:
            return None

        # Multi-unit schematic symbols include one SVG per unit followed by the footprint SVG;
        # scan from the end for the footprint SVG containing pad groups.
        fallback_svg: Optional[str] = None
        for item in reversed(results):
            if not isinstance(item, dict):
                continue
            svg = item.get("svg")
            if not isinstance(svg, str) or not svg:
                continue
            if 'c_partid="part_pad"' in svg:
                return svg
            if fallback_svg is None:
                fallback_svg = svg
        return fallback_svg

    def get_easyeda_pads(self, lcsc_code: str) -> Optional[Dict[str, Tuple[float, float]]]:
        if lcsc_code not in self._svg_pad_cache:
            svg = self._fetcher(lcsc_code)
            pads = parse_easyeda_svg_pads(svg) if svg else None
            self._svg_pad_cache[lcsc_code] = pads or None
        return self._svg_pad_cache[lcsc_code]

    def resolve_offset(
        self,
        footprint,
        footprint_name: str,
        lcsc_code: Optional[str],
        physical_layer: str,
        kicad_rotation_deg: float,
    ) -> Optional[float]:
        """Return exact CCW offset (0/90/180/270) for this footprint+LCSC pair, or None.

        ``physical_layer`` must come from ``footprint.GetLayer()`` (not ``FT Layer Override``).
        """
        code = normalize_lcsc_code(lcsc_code)
        if not code:
            return None

        pads_obj = footprint.Pads()
        if not should_query_easyeda(footprint_name, len(pads_obj)):
            return None

        easyeda_pads = self.get_easyeda_pads(code)
        if not easyeda_pads:
            return None

        kicad_pads = extract_kicad_footprint_pads(footprint, physical_layer, kicad_rotation_deg)
        return solve_rotation_offset(kicad_pads, easyeda_pads)
