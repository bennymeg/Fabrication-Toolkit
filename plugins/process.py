# For better annotation.
from __future__ import annotations

# System base libraries
import os
import re
import csv
import math
import shutil
import subprocess
from collections import defaultdict
from typing import Tuple

# Interaction with KiCad IPC API (KiCad 11+).
from kipy.board_types import Pad
from kipy.geometry import Box2
from kipy.proto.board.board_commands_pb2 import BoardOriginType
from kipy.proto.board.board_types_pb2 import BoardLayer, FootprintMountingStyle

from .utils import (
    find_kicad_cli_executable,
    footprint_has_field,
    footprint_get_field,
    get_board_file_path,
    get_plot_plan,
)

# Application definitions.
from .config import *


class ProcessManager:
    def __init__(self, board, kicad=None, kicad_cli=None):
        if board is None:
            raise ValueError("A kipy Board instance is required.")
        self.board = board
        self.kicad = kicad
        self.kicad_cli = kicad_cli or find_kicad_cli_executable(kicad)
        self.bom = []
        self.components = []
        self._temp_board_path = None
        self._aux_origin = None
        self.__rotation_db = self.__read_rotation_db()

    @staticmethod
    def normalize_filename(filename):
        return re.sub(r'[^\w\s\.\-]', '', filename)

    @staticmethod
    def _format_coordinate(value, precision=6):
        '''Round off floating-point residue and render as fixed-point (never scientific) notation.'''
        value = round(value, precision)
        if value == 0:
            value = 0.0  # avoid "-0"
        return f'{value:.{precision}f}'.rstrip('0').rstrip('.') or '0'

    def _run_kicad_cli(self, args):
        cmd = [self.kicad_cli, *args]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            details = (result.stderr or result.stdout or '').strip()
            raise RuntimeError(f"kicad-cli failed ({result.returncode}): {details}")
        return result

    def _get_board_snapshot_path(self, temp_dir):
        '''Write the live board state from KiCad IPC memory to a temporary .kicad_pcb file.'''
        if self._temp_board_path and os.path.exists(self._temp_board_path):
            return self._temp_board_path

        board_file_path = get_board_file_path(self.board)
        base_name = os.path.basename(board_file_path) or 'board.kicad_pcb'
        snapshot_dir = temp_dir + "_src"
        os.makedirs(snapshot_dir, exist_ok=True)
        snapshot_path = os.path.join(snapshot_dir, base_name)

        board_content = self.board.get_as_string()
        with open(snapshot_path, 'w', encoding='utf-8') as f:
            f.write(board_content)

        # Copy sibling .kicad_pro if it exists so project text variables are preserved for kicad-cli
        if board_file_path and os.path.exists(board_file_path):
            pro_src = os.path.splitext(board_file_path)[0] + '.kicad_pro'
            if os.path.exists(pro_src):
                pro_dst = os.path.splitext(snapshot_path)[0] + '.kicad_pro'
                shutil.copy2(pro_src, pro_dst)

        self._temp_board_path = snapshot_path
        return snapshot_path

    def cleanup_snapshot(self):
        if self._temp_board_path:
            snapshot_dir = os.path.dirname(self._temp_board_path)
            if os.path.isdir(snapshot_dir):
                shutil.rmtree(snapshot_dir, ignore_errors=True)
            self._temp_board_path = None

    def _get_aux_origin(self):
        if self._aux_origin is None:
            self._aux_origin = self.board.get_origin(BoardOriginType.BOT_DRILL)
        return self._aux_origin

    def update_zone_fills(self):
        '''Verify all zones have up-to-date fills.'''
        self.board.refill_zones(block=True)
        # Invalidate cached snapshot so exports pick up refilled zones
        self.cleanup_snapshot()

    def generate_gerber(self, temp_dir, extra_layers, extend_edge_cuts, alternative_edge_cuts, all_active_layers):
        '''Generate the Gerber files using kicad-cli.'''
        board_path = self._get_board_snapshot_path(temp_dir)

        if extra_layers is not None:
            extra_layers = [element.strip() for element in extra_layers.strip().split(',') if element.strip()]
        else:
            extra_layers = []

        selected_std_layers = []
        for std_name, layer_id, user_name in get_plot_plan(self.board):
            if (all_active_layers or layer_id in standardLayers) or user_name in extra_layers or std_name in extra_layers:
                if std_name not in selected_std_layers:
                    selected_std_layers.append(std_name)

        common_flags = [
            '--output', temp_dir,
            '--no-x2',
            '--subtract-soldermask',
            '--use-drill-file-origin',
        ]

        has_edge_cuts = 'Edge.Cuts' in selected_std_layers
        if has_edge_cuts and (extend_edge_cuts or alternative_edge_cuts):
            other_layers = [layer for layer in selected_std_layers if layer != 'Edge.Cuts']
            if other_layers:
                self._run_kicad_cli([
                    'pcb', 'export', 'gerbers',
                    *common_flags,
                    '--layers', ','.join(other_layers),
                    board_path,
                ])

            edge_layers = ['User.2'] if alternative_edge_cuts else ['Edge.Cuts']
            edge_common_layers = []
            if extend_edge_cuts:
                if 'Edge.Cuts' not in edge_layers:
                    edge_common_layers.append('Edge.Cuts')
                edge_common_layers.append('User.1')

            edge_args = [
                'pcb', 'export', 'gerbers',
                *common_flags,
                '--layers', ','.join(edge_layers),
            ]
            if edge_common_layers:
                edge_args.extend(['--common-layers', ','.join(edge_common_layers)])
            edge_args.append(board_path)
            self._run_kicad_cli(edge_args)
        elif selected_std_layers:
            self._run_kicad_cli([
                'pcb', 'export', 'gerbers',
                *common_flags,
                '--layers', ','.join(selected_std_layers),
                board_path,
            ])

    def generate_drills(self, temp_dir):
        '''Generate the drill file using kicad-cli.'''
        board_path = self._get_board_snapshot_path(temp_dir)
        self._run_kicad_cli([
            'pcb', 'export', 'drill',
            '--output', temp_dir,
            '--format', 'excellon',
            '--drill-origin', 'plot',
            '--excellon-zeros-format', 'decimal',
            '--excellon-units', 'mm',
            '--generate-map',
            '--map-format', 'gerberx2',
            board_path,
        ])

    def generate_netlist(self, temp_dir):
        '''Generate the connection netlist using kicad-cli.'''
        board_path = self._get_board_snapshot_path(temp_dir)
        self._run_kicad_cli([
            'pcb', 'export', 'ipcd356',
            '--output', os.path.join(temp_dir, netlistFileName),
            board_path,
        ])

    def _get_footprint_rotation(self, footprint):
        return footprint.orientation.degrees

    def _get_footprint_position(self, footprint):
        """Calculate position based on center of pads / bounding box."""
        origin_type = self._get_origin_from_footprint(footprint)
        raw_pos = (footprint.position.x, footprint.position.y)

        if origin_type == 'Anchor':
            return raw_pos

        # if type_origin == 'Center' or anything else
        pads = [item for item in footprint.definition.items if isinstance(item, Pad)]
        if len(pads) == 0:
            return raw_pos

        footprint_rotation = self._get_footprint_rotation(footprint)
        footprint_rotated = footprint_rotation % 90 != 0

        if footprint_rotated:
            # Rotate pad positions back to 0 degrees around footprint anchor, compute center, then rotate back
            rad = footprint_rotation / 180.0 * math.pi
            rsin = math.sin(rad)
            rcos = math.cos(rad)

            unrotated_xs = []
            unrotated_ys = []
            for pad in pads:
                dx = pad.position.x - raw_pos[0]
                dy = pad.position.y - raw_pos[1]
                ux = dx * rcos - dy * rsin
                uy = dx * rsin + dy * rcos
                unrotated_xs.append(ux)
                unrotated_ys.append(uy)

            cx = (min(unrotated_xs) + max(unrotated_xs)) / 2.0
            cy = (min(unrotated_ys) + max(unrotated_ys)) / 2.0

            rx = cx * rcos + cy * rsin
            ry = -cx * rsin + cy * rcos
            return (raw_pos[0] + rx, raw_pos[1] + ry)

        # For 0/90/180/270 degree footprints, axis-aligned pad bounding boxes from KiCad are exact
        bboxes = self.board.get_item_bounding_box(pads, include_text=False)
        if bboxes:
            merged = Box2.from_pos_size(bboxes[0].pos, bboxes[0].size)
            for bbox in bboxes[1:]:
                merged.merge(bbox)
            center = merged.center()
            return (center.x, center.y)

        return raw_pos

    def generate_tables(self, temp_dir, auto_translate, exclude_dnp):
        '''Generate the data tables.'''
        footprints = list(self.board.get_footprints())

        # sort footprint after designator
        footprints.sort(key=lambda x: x.reference_field.text.value.upper())

        # unique designator dictionary
        footprint_designators = defaultdict(int)
        for footprint in footprints:
            ref = footprint.reference_field.text.value.upper()
            footprint_designators[ref] += 1
        bom_designators = footprint_designators.copy()

        if len(footprint_designators.items()) > 0:
            with open(os.path.join(temp_dir, designatorsFileName), 'w', encoding='utf-8-sig') as f:
                for key, value in footprint_designators.items():
                    f.write('%s:%s\n' % (key, value))

        aux_origin = self._get_aux_origin()

        for footprint in footprints:
            ref = footprint.reference_field.text.value.upper()
            val = footprint.value_field.text.value
            lib_id = footprint.definition.id
            footprint_name = str(lib_id.name)
            lib_nickname = str(lib_id.library) if lib_id.library else None

            layer = self._get_layer_override_from_footprint(footprint)

            is_dnp = (
                footprint_has_field(footprint, 'dnp')
                or (val.upper() == 'DNP')
                or footprint.attributes.do_not_populate
            )
            skip_dnp = exclude_dnp and is_dnp

            if not footprint.attributes.exclude_from_position_files and not is_dnp:
                # append unique ID if duplicate footprint designator
                unique_id = ""
                if footprint_designators[ref] > 1:
                    unique_id = str(footprint_designators[ref])
                    footprint_designators[ref] -= 1

                designator = "{}{}{}".format(ref, "" if unique_id == "" else "_", unique_id)
                position = self._get_footprint_position(footprint)
                mid_x = (position[0] - aux_origin.x) / 1000000.0
                mid_y = (position[1] - aux_origin.y) * -1.0 / 1000000.0
                rotation = self._get_footprint_rotation(footprint)
                rotation_offset_db = self._get_rotation_from_db(footprint_name, lib_nickname)
                rotation_offset_manual = self._get_rotation_offset_from_footprint(footprint)

                # position offset needs to take rotation into account
                pos_offset = self._get_position_offset_from_footprint(footprint)
                if auto_translate:
                    pos_offset_db = self._get_position_offset_from_db(footprint_name, lib_nickname)
                    pos_offset = (pos_offset[0] + pos_offset_db[0], pos_offset[1] + pos_offset_db[1])

                rsin = math.sin(rotation / 180 * math.pi)
                rcos = math.cos(rotation / 180 * math.pi)

                if layer == 'bottom':
                    pos_offset = (pos_offset[0] * rcos + pos_offset[1] * rsin, pos_offset[0] * rsin - pos_offset[1] * rcos)
                else:
                    pos_offset = (pos_offset[0] * rcos - pos_offset[1] * rsin, pos_offset[0] * rsin + pos_offset[1] * rcos)
                mid_x, mid_y = tuple(map(sum, zip((mid_x, mid_y), pos_offset)))

                # JLC expect 'Rotation' to be 'as viewed from above component', so bottom needs inverting, and ends up 180 degrees out as well
                if layer == 'bottom':
                    rotation = (180.0 - rotation)

                if auto_translate:
                    rotation += rotation_offset_db

                rotation = (rotation + rotation_offset_manual) % 360.0

                self.components.append({
                    'Designator': designator,
                    'Mid X': self._format_coordinate(mid_x),
                    'Mid Y': self._format_coordinate(mid_y),
                    'Rotation': self._format_coordinate(rotation),
                    'Layer': layer,
                })

            if not footprint.attributes.exclude_from_bill_of_materials and not skip_dnp:
                # append unique ID if we are dealing with duplicate bom designator
                unique_id = ""
                if bom_designators[ref] > 1:
                    unique_id = str(bom_designators[ref])
                    bom_designators[ref] -= 1

                # merge similar parts into single entry
                insert = True
                for component in self.bom:
                    same_footprint = component['Footprint'] == self._normalize_footprint_name(footprint_name)
                    same_value = component['Value'].upper() == val.upper()
                    same_lcsc = component['LCSC Part #'] == self._get_mpn_from_footprint(footprint)
                    under_limit = component['Quantity'] < bomRowLimit

                    if same_footprint and same_value and same_lcsc and under_limit:
                        component['Designator'] += ", " + "{}{}{}".format(ref, "" if unique_id == "" else "_", unique_id)
                        component['Quantity'] += 1
                        insert = False
                        break

                # add component to BOM
                if insert:
                    self.bom.append({
                        'Designator': "{}{}{}".format(ref, "" if unique_id == "" else "_", unique_id),
                        'Footprint': self._normalize_footprint_name(footprint_name),
                        'Quantity': 1,
                        'Value': val,
                        'LCSC Part #': self._get_mpn_from_footprint(footprint),
                    })

    def generate_positions(self, temp_dir):
        '''Generate the position file.'''
        if len(self.components) > 0:
            with open(os.path.join(temp_dir, placementFileName), 'w', newline='', encoding='utf-8-sig') as outfile:
                csv_writer = csv.writer(outfile)
                csv_writer.writerow(self.components[0].keys())

                for component in self.components:
                    if '**' not in component['Designator']:
                        csv_writer.writerow(component.values())

    def generate_bom(self, temp_dir):
        '''Generate the bom file.'''
        if len(self.bom) > 0:
            with open(os.path.join(temp_dir, bomFileName), 'w', newline='', encoding='utf-8-sig') as outfile:
                csv_writer = csv.writer(outfile)
                csv_writer.writerow(self.bom[0].keys())

                for component in self.bom:
                    if '**' not in component['Designator']:
                        csv_writer.writerow(component.values())

    def generate_archive(self, temp_dir, temp_file):
        '''Generate the archive file.'''
        temp_file = shutil.make_archive(temp_file, 'zip', temp_dir)
        temp_file = shutil.move(temp_file, temp_dir)

        # remove non essential files
        for item in os.listdir(temp_dir):
            if not item.endswith(".zip") and not item.endswith(".csv") and not item.endswith(".ipc"):
                os.remove(os.path.join(temp_dir, item))

        return temp_file

    """ Private """

    def __read_rotation_db(self, filename: str = os.path.join(os.path.dirname(__file__), 'transformations.csv')) -> dict[str, float]:
        '''Read the rotations.cf config file so we know what rotations to apply later.'''
        db = {}

        with open(filename, newline='') as csvfile:
            csvDialect = csv.Sniffer().sniff(csvfile.read(1024))
            csvfile.seek(0)
            csvData = csv.DictReader(csvfile, fieldnames=["footprint", "rotation", "x", "y"],
                                     restkey="extra", restval="0", dialect=csvDialect)

            rowNum = 0
            for row in csvData:
                rowNum = rowNum + 1
                if rowNum == 1:
                    continue

                if len(row) > 4:
                    raise RuntimeError("{}: Too many fields found in row {}: {}".format(filename, rowNum, row))

                if row['rotation'] == "":
                    rotation = 0.0
                else:
                    try:
                        rotation = float(row['rotation'])
                    except ValueError:
                        raise RuntimeError("{}: Non-numeric rotation value found in row {}".format(filename, rowNum))

                if row['x'] == "":
                    delta_x = 0.0
                else:
                    try:
                        delta_x = float(row['x'])
                    except ValueError:
                        raise RuntimeError("{}: Non-numeric translation value found in row {}".format(filename, rowNum))

                if row['y'] == "":
                    delta_y = 0.0
                else:
                    try:
                        delta_y = float(row['y'])
                    except ValueError:
                        raise RuntimeError("{}: Non-numeric translation value found in row {}".format(filename, rowNum))

                db[rowNum] = {}
                db[rowNum]['name'] = row['footprint']
                db[rowNum]['rotation'] = rotation
                db[rowNum]['x'] = delta_x
                db[rowNum]['y'] = delta_y

        return db

    def _get_rotation_from_db(self, footprint: str, lib_nickname: str = None) -> float:
        '''Get the rotation to be added from the database file.'''
        for entry in self.__rotation_db.items():
            if re.search(':', entry[1]['name']):
                if re.search(entry[1]['name'], footprint):
                    return float(entry[1]['rotation'])
            else:
                footprint_segments = footprint.split(':')
                check = footprint_segments[0] if len(footprint_segments) == 1 else footprint_segments[1]
                if re.search(entry[1]['name'], check):
                    return float(entry[1]['rotation'])

        if lib_nickname:
            for entry in self.__rotation_db.items():
                if re.search(entry[1]['name'], lib_nickname):
                    return float(entry[1]['rotation'])

        return 0.0

    def _get_position_offset_from_db(self, footprint: str, lib_nickname: str = None) -> Tuple[float, float]:
        '''Get the position offset to be added from the database file.'''
        for entry in self.__rotation_db.items():
            if re.search(':', entry[1]['name']):
                if re.search(entry[1]['name'], footprint):
                    return (float(entry[1]['x']), float(entry[1]['y']))
            else:
                footprint_segments = footprint.split(':')
                check = footprint_segments[0] if len(footprint_segments) == 1 else footprint_segments[1]
                if re.search(entry[1]['name'], check):
                    return (float(entry[1]['x']), float(entry[1]['y']))

        if lib_nickname:
            for entry in self.__rotation_db.items():
                if re.search(entry[1]['name'], lib_nickname):
                    return (float(entry[1]['x']), float(entry[1]['y']))

        return (0.0, 0.0)

    def _get_mpn_from_footprint(self, footprint) -> str:
        '''Get the MPN/LCSC stock code from standard symbol fields.'''
        supplier_names = ['LCSC', 'JLCPCB']
        pn_abbrevs = ['Part #', 'Part', 'PN', 'P/N', 'Part No.', 'Part Number']
        keys = [(sn + " " + abr) for sn in supplier_names for abr in pn_abbrevs]
        fallback_keys = ['LCSC', 'JLC', 'MPN', 'Mpn', 'mpn']

        if footprint_has_field(footprint, 'dnp'):
            return 'DNP'

        for key in keys + fallback_keys:
            if footprint_has_field(footprint, key) and '' != footprint_get_field(footprint, key):
                return footprint_get_field(footprint, key)
        return None

    def _get_layer_override_from_footprint(self, footprint) -> str:
        '''Get the layer override from standard symbol fields.'''
        keys = ['FT Layer Override']
        fallback_keys = ['Layer Override', 'LayerOverride']

        layer = {
            BoardLayer.BL_F_Cu: 'top',
            BoardLayer.BL_B_Cu: 'bottom',
        }.get(footprint.layer)

        for key in keys + fallback_keys:
            if footprint_has_field(footprint, key):
                temp_layer = footprint_get_field(footprint, key)
                if len(temp_layer) > 0:
                    if temp_layer[0] in ('b', 'B'):
                        layer = "bottom"
                        break
                    elif temp_layer[0] in ('t', 'T'):
                        layer = "top"
                        break

        return layer

    def _get_rotation_offset_from_footprint(self, footprint) -> float:
        '''Get the rotation offset from standard symbol fields.'''
        keys = ['FT Rotation Offset']
        fallback_keys = ['Rotation Offset', 'RotOffset']

        offset = ""

        for key in keys + fallback_keys:
            if footprint_has_field(footprint, key):
                offset = footprint_get_field(footprint, key)
                break

        if offset is None or offset == "":
            return 0.0
        try:
            return float(offset)
        except ValueError:
            raise RuntimeError("Rotation offset of {} is not a valid number".format(footprint.reference_field.text.value))

    def _get_position_offset_from_footprint(self, footprint) -> Tuple[float, float]:
        '''Get the position offset from standard symbol fields.'''
        keys = ['FT Position Offset']
        fallback_keys = ['Position Offset', 'PosOffset']

        offset = ""

        for key in keys + fallback_keys:
            if footprint_has_field(footprint, key):
                offset = footprint_get_field(footprint, key)
                break

        if offset == "":
            return (0.0, 0.0)
        try:
            offset = offset.split(",")
            return (float(offset[0]), float(offset[1]))
        except Exception:
            raise RuntimeError("Position offset of {} is not a valid pair of numbers".format(footprint.reference_field.text.value))

    def _get_origin_from_footprint(self, footprint) -> str:
        '''Get the origin from standard symbol fields.'''
        keys = ['FT Origin']
        fallback_keys = ['Origin']

        if footprint.attributes.mounting_style == FootprintMountingStyle.FMS_SMD:
            origin_type = 'Anchor'
        else:
            origin_type = 'Center'

        for key in keys + fallback_keys:
            if footprint_has_field(footprint, key):
                origin_type_override = str(footprint_get_field(footprint, key)).strip().capitalize()
                if origin_type_override in ['Anchor', 'Center']:
                    origin_type = origin_type_override
                break

        return origin_type

    def _normalize_footprint_name(self, footprint) -> str:
        # replace footprint names of resistors, capacitors, inductors, diodes, LEDs, fuses etc, with the footprint size only
        pattern = re.compile(r'^(\w*_SMD:)?\w{1,4}_(\d+)_\d+Metric.*$')
        return pattern.sub(r'\2', footprint)
