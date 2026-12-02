import http.client
import math
import unittest
from unittest.mock import patch

from plugins.lcsc_rotation import (
    EasyEDARotationResolver,
    extract_kicad_footprint_pads,
    normalize_lcsc_code,
    parse_easyeda_svg_pads,
    should_query_easyeda,
    solve_rotation_offset,
)


class _FakePad:
    def __init__(self, number, x_mm, y_mm):
        self._num = str(number)
        self._pos = (int(round(x_mm * 1_000_000)), int(round(y_mm * 1_000_000)))

    def GetNumber(self):
        return self._num

    def GetPosition(self):
        return self._pos


class _FakeFootprint:
    def __init__(self, ax_mm, ay_mm, pads):
        self._pos = (int(round(ax_mm * 1_000_000)), int(round(ay_mm * 1_000_000)))
        self._pads = pads

    def GetPosition(self):
        return self._pos

    def Pads(self):
        return self._pads


def _place_kicad_pads(lib_pads, ax, ay, layer, theta_deg):
    """Synthesize board-space KiCad pad positions (Y-down mm) from 0-deg top-view Y-up library pads."""
    is_bottom = layer == "bottom"
    base = (180.0 - theta_deg) if is_bottom else theta_deg
    rad = math.radians(base)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    placed = []
    for num, vx, vy in lib_pads:
        rx = vx * cos_a - vy * sin_a
        ry = vx * sin_a + vy * cos_a
        if is_bottom:
            rx = -rx
        # Convert Y-up offset back to KiCad board Y-down coordinates
        placed.append(_FakePad(num, ax + rx, ay - ry))
    return _FakeFootprint(ax, ay, placed)


def _make_svg(pads_mm):
    """Build a minimal EasyEDA footprint SVG from Y-up mm pads."""
    items = []
    for num, x_mm, y_mm in pads_mm:
        cx = 4000.0 + x_mm / 0.254
        cy = 3000.0 - y_mm / 0.254  # EasyEDA SVG is Y-down
        items.append(
            f'<g c_partid="part_pad" c_origin="{cx:.3f},{cy:.3f}" number="{num}"></g>'
        )
    return "<svg>" + "".join(items) + "</svg>"


class TestLcscRotation(unittest.TestCase):
    def test_normalize_lcsc_code(self):
        self.assertEqual(normalize_lcsc_code(" c1849471 "), "C1849471")
        self.assertEqual(normalize_lcsc_code("C136279"), "C136279")
        self.assertIsNone(normalize_lcsc_code(""))
        self.assertIsNone(normalize_lcsc_code("DNP"))
        self.assertIsNone(normalize_lcsc_code("TPS26601RHFR"))

    def test_should_query_skips_symmetric_two_pad_passives(self):
        self.assertFalse(should_query_easyeda("R_0402_1005Metric", 2))
        self.assertFalse(should_query_easyeda("Capacitor_SMD:C_0603_1608Metric", 2))
        self.assertTrue(should_query_easyeda("CP_Elec_8x6.9", 2))
        self.assertTrue(should_query_easyeda("JST_PH_S2B-PH-K_1x02_P2.00mm_Horizontal", 2))
        self.assertTrue(should_query_easyeda("SOT-23-6", 6))

    def test_same_sot23_6_package_different_lcsc_orientations(self):
        # Standard KiCad SOT-23-6 (Y-up mm): pin 1 top-left, CCW
        kicad_sot23_6 = {
            "1": (-1.1375, 0.95),
            "2": (-1.1375, 0.0),
            "3": (-1.1375, -0.95),
            "4": (1.1375, -0.95),
            "5": (1.1375, 0.0),
            "6": (1.1375, 0.95),
        }
        # LCSC C131941 style: rotated 180 deg relative to KiCad (pin 1 bottom-right)
        ee_180 = {k: (-x, -y) for k, (x, y) in kicad_sot23_6.items()}
        self.assertEqual(solve_rotation_offset(kicad_sot23_6, ee_180), 180.0)

        # LCSC C403721 / C219181 / C33002 style: rotated 90 deg CCW relative to KiCad -> needs +270 deg
        ee_270 = {k: (-y, x) for k, (x, y) in kicad_sot23_6.items()}
        self.assertEqual(solve_rotation_offset(kicad_sot23_6, ee_270), 270.0)

    def test_polarized_capacitor_0_vs_180(self):
        # KiCad CP_Elec_8x6.9: pad 1 (+) on left, pad 2 (-) on right
        kicad_cap = {"1": (-3.475, 0.0), "2": (3.475, 0.0)}
        # LCSC C136279 (Panasonic 25SVPF100M): pad 1 (+) also on left -> 0 deg (not 180!)
        ee_same = {"1": (-3.266, 0.0), "2": (3.266, 0.0)}
        self.assertEqual(solve_rotation_offset(kicad_cap, ee_same), 0.0)

        # Legacy EasyEDA cap with pad 1 on right -> 180 deg
        ee_flipped = {"1": (3.266, 0.0), "2": (-3.266, 0.0)}
        self.assertEqual(solve_rotation_offset(kicad_cap, ee_flipped), 180.0)

    def test_bga_and_bottom_layer_extraction(self):
        # Rectangular BGA (like LTM4671): A1 top-left in KiCad, bottom-left in EasyEDA -> +270 deg
        lib_pads = [
            ("A1", -4.0, 7.2),
            ("A2", -3.2, 7.2),
            ("B1", -4.0, 6.4),
            ("W1", -4.0, -7.2),
            ("W11", 4.0, -7.2),
        ]
        # EasyEDA footprint rotated +90 deg CCW relative to KiCad (needs +270 deg to align)
        ee_svg = _make_svg([(n, -y, x) for n, x, y in lib_pads])
        ee_pads = parse_easyeda_svg_pads(ee_svg)

        for layer in ("top", "bottom"):
            for theta in (0.0, 90.0, 180.0, -90.0):
                fp = _place_kicad_pads(lib_pads, 177.0, 91.0, layer, theta)
                extracted = extract_kicad_footprint_pads(fp, layer, theta)
                self.assertEqual(solve_rotation_offset(extracted, ee_pads), 270.0)

    def test_resolver_caches_and_falls_back_gracefully(self):
        calls = []
        lib_pads = [
            ("1", -1.1375, 0.95),
            ("2", -1.1375, 0.0),
            ("3", -1.1375, -0.95),
            ("4", 1.1375, -0.95),
            ("5", 1.1375, 0.0),
            ("6", 1.1375, 0.95),
        ]
        ee_svg = _make_svg([(n, -y, x) for n, x, y in lib_pads])

        def fake_fetch(code):
            calls.append(code)
            return ee_svg if code == "C403721" else None

        resolver = EasyEDARotationResolver(fetcher=fake_fetch)
        fp = _place_kicad_pads(lib_pads, 100.0, 50.0, "bottom", 180.0)

        self.assertEqual(resolver.resolve_offset(fp, "SOT-23-6", "C403721", "bottom", 180.0), 270.0)
        self.assertEqual(resolver.resolve_offset(fp, "SOT-23-6", "C403721", "bottom", 180.0), 270.0)
        self.assertEqual(calls, ["C403721"])  # cached

        # Missing SVG -> returns None cleanly (caller falls back to transformations.csv)
        self.assertIsNone(resolver.resolve_offset(fp, "SOT-23-6", "C999999", "bottom", 180.0))

    def test_duplicate_shield_pad_numbers_are_ignored(self):
        # Connectors often share one pad number (e.g. "11") across 4 shield tabs in arbitrary order.
        lib_pads = [
            ("1", 2.8, 7.5),
            ("2", 1.7, 7.5),
            ("8", -4.9, 7.5),
            ("11", -6.8, -3.4),
            ("11", 6.7, 7.4),
        ]
        # Reverse the order of duplicate "11" pads in EasyEDA SVG
        ee_svg = _make_svg([
            ("1", 2.8, 7.5),
            ("2", 1.7, 7.5),
            ("8", -4.9, 7.5),
            ("11", 6.7, 7.4),
            ("11", -6.8, -3.4),
        ])
        fp = _place_kicad_pads(lib_pads, 125.0, 164.5, "top", 0.0)
        extracted = extract_kicad_footprint_pads(fp, "top", 0.0)
        ee_pads = parse_easyeda_svg_pads(ee_svg)
        self.assertNotIn("11", extracted)
        self.assertNotIn("11", ee_pads)
        self.assertEqual(solve_rotation_offset(extracted, ee_pads), 0.0)

    def test_connector_tolerates_one_mismatched_detect_pin(self):
        # 9 signal pins align to 0.001 mm while 1 mechanical/detect pin ("10") differs in numbering.
        kp = {str(i): (3.0 - i * 1.1, 7.55) for i in range(1, 10)}
        kp["10"] = (-6.75, -2.95)
        ep = {str(i): (3.0 - i * 1.1, 7.55) for i in range(1, 10)}
        ep["10"] = (-6.75, 3.25)
        self.assertEqual(solve_rotation_offset(kp, ep), 0.0)

    def test_resolver_recomputes_when_board_local_footprint_geometry_changes(self):
        calls = []
        lib_pads_1 = [
            ("1", -1.1375, 0.95),
            ("2", -1.1375, 0.0),
            ("3", -1.1375, -0.95),
            ("4", 1.1375, -0.95),
            ("5", 1.1375, 0.0),
            ("6", 1.1375, 0.95),
        ]
        # Second placement keeps the exact same footprint_name & LCSC code, but its local pads
        # are drawn rotated 90 deg CCW relative to the first placement.
        lib_pads_2 = [(n, -y, x) for n, x, y in lib_pads_1]
        ee_svg = _make_svg([(n, -y, x) for n, x, y in lib_pads_1])

        def fake_fetch(code):
            calls.append(code)
            return ee_svg

        resolver = EasyEDARotationResolver(fetcher=fake_fetch)
        fp1 = _place_kicad_pads(lib_pads_1, 10.0, 20.0, "top", 0.0)
        fp2 = _place_kicad_pads(lib_pads_2, 30.0, 40.0, "top", 0.0)

        self.assertEqual(resolver.resolve_offset(fp1, "CustomSOT", "C403721", "top", 0.0), 270.0)
        self.assertEqual(resolver.resolve_offset(fp2, "CustomSOT", "C403721", "top", 0.0), 0.0)
        self.assertEqual(calls, ["C403721"])  # SVG downloaded only once

    def test_rejects_mismatched_pin_count_sharing_only_two_pins(self):
        kicad_20 = {str(i): (float(i), 1.0 if i <= 10 else -1.0) for i in range(1, 21)}
        ee_2 = {"1": kicad_20["2"], "2": kicad_20["1"]}  # 180-deg flipped 2-pin part sharing 1 & 2
        self.assertIsNone(solve_rotation_offset(kicad_20, ee_2))

    def test_physical_layer_preserves_top_pad_order_under_layer_override(self):
        # Vertically separated 2-pin part physically on F.Cu at 0 deg; FT Layer Override = 'bottom'.
        lib_pads = [("1", 0.0, 2.0), ("2", 0.0, -2.0)]
        ee_svg = _make_svg(lib_pads)
        resolver = EasyEDARotationResolver(fetcher=lambda _code: ee_svg)
        fp = _place_kicad_pads(lib_pads, 50.0, 50.0, "top", 0.0)

        # Using physical_layer="top" preserves exact 0.0 match (whereas "bottom" would invert to 180.0).
        self.assertEqual(resolver.resolve_offset(fp, "CustomHeader2", "C123456", "top", 0.0), 0.0)
        self.assertEqual(resolver.resolve_offset(fp, "CustomHeader2", "C123456", "bottom", 0.0), 180.0)

    def test_fetch_handles_incomplete_read_and_malformed_json(self):
        resolver = EasyEDARotationResolver()

        class _BrokenResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                raise http.client.IncompleteRead(b'{"partial":')

        class _StaticResp:
            def __init__(self, body: bytes):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._body

        with patch("urllib.request.urlopen", return_value=_BrokenResp()):
            self.assertIsNone(resolver._fetch_svgs("C111111"))

        for bad_json in (
            b"[]",
            b'{"result": "not-a-list"}',
            b'{"result": [123, {"svg": null}]}',
        ):
            with patch("urllib.request.urlopen", return_value=_StaticResp(bad_json)):
                self.assertIsNone(resolver._fetch_svgs("C111111"))

        # Multi-unit response where footprint SVG (containing part_pad) is not last: still found.
        good_json = (
            b'{"result": ['
            b'{"svg": "<svg><g c_partid=\\"part_pad\\" c_origin=\\"4000,3000\\" number=\\"1\\"></g></svg>"},'
            b'{"svg": "<svg><text>note</text></svg>"}'
            b']}'
        )
        with patch("urllib.request.urlopen", return_value=_StaticResp(good_json)):
            svg = resolver._fetch_svgs("C111111")
            self.assertIsNotNone(svg)
            self.assertIn('c_partid="part_pad"', svg)

        malformed_svg = '<svg><g c_partid="part_pad" c_origin=".,1" number="1"></g></svg>'
        self.assertEqual(parse_easyeda_svg_pads(malformed_svg), {})
        bad_coord_resolver = EasyEDARotationResolver(fetcher=lambda _code: malformed_svg)
        self.assertIsNone(bad_coord_resolver.get_easyeda_pads("C111111"))


if __name__ == "__main__":
    unittest.main()
