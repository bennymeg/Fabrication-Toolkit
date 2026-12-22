import os
import csv
import wx
import pcbnew  # type: ignore
import shutil
import tempfile
import webbrowser
import datetime
import logging
from threading import Thread
from .events import StatusEvent
from .process import ProcessManager
from .config import *
from .options import *
from .utils import print_cli_progress_bar


def get_qty_multipliers(board):
    """Read custom Qty / BOM_Qty fields from PCB footprints (case-insensitive).

    Supports components that use a single schematic symbol and combined PCB
    footprint (such as a 20 mm fuse holder consisting of two separate clips)
    where multiple identical physical parts must be ordered and assembled.
    """
    multipliers = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference().strip()
        qty_str = ""

        # 1. KiCad 9 GetFieldText() lookup
        if hasattr(fp, "GetFieldText"):
            for name in ("Qty", "QTY", "qty", "BOM_Qty", "BOM_QTY"):
                try:
                    val = fp.GetFieldText(name).strip()
                    if val:
                        qty_str = val
                        break
                except Exception:
                    pass

        # 2. KiCad 9 GetProperties() dictionary fallback
        if not qty_str and hasattr(fp, "GetProperties"):
            try:
                for k, v in fp.GetProperties().items():
                    if str(k).strip().upper() in ("QTY", "BOM_QTY"):
                        qty_str = str(v).strip()
                        break
            except Exception:
                pass

        # 3. Legacy / SWIG GetFields() fallback
        if not qty_str and hasattr(fp, "GetFields"):
            try:
                for field in fp.GetFields():
                    if field.GetName().strip().upper() in ("QTY", "BOM_QTY"):
                        qty_str = field.GetText().strip()
                        break
            except Exception:
                pass

        if qty_str.isdigit() and int(qty_str) > 1:
            multipliers[ref] = int(qty_str)

    return multipliers


def fix_multi_part_bom(temp_dir, board):
    """Expand designators (e.g. F1 -> F1_1, F1_2) and update quantities in both
    the BOM CSV and designators file for footprints with Qty / BOM_Qty > 1.
    """
    multipliers = get_qty_multipliers(board)
    if not multipliers:
        return

    # Expand designators and multiply quantity in bom.csv
    bom_path = os.path.join(temp_dir, bomFileName)
    if os.path.exists(bom_path):
        rows = []
        with open(bom_path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames
            des_col = fieldnames[0]  # Targets 'Designator' safely even with BOM/header variations
            for row in reader:
                refs = [r.strip() for r in row[des_col].split(",") if r.strip()]
                expanded = []
                for r in refs:
                    qty = multipliers.get(r, 1)
                    if qty > 1:
                        expanded.extend([f"{r}_{i}" for i in range(1, qty + 1)])
                    else:
                        expanded.append(r)
                row[des_col] = ", ".join(expanded)
                if "Quantity" in row:
                    row["Quantity"] = str(len(expanded))
                rows.append(row)

        with open(bom_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    # Keep designators.csv synchronized with the expanded BOM designators (F1:1 -> F1_1:1, F1_2:1)
    designators_path = os.path.join(temp_dir, designatorsFileName)
    if os.path.exists(designators_path):
        new_lines = []
        with open(designators_path, "r", encoding="utf-8-sig") as f:
            for line in f:
                stripped = line.strip()
                if ":" in stripped:
                    ref_part, count_part = stripped.split(":", 1)
                    ref = ref_part.strip()
                    qty = multipliers.get(ref, 1)
                    if qty > 1:
                        for i in range(1, qty + 1):
                            new_lines.append(f"{ref}_{i}:{count_part}\n")
                    else:
                        new_lines.append(line)
                else:
                    new_lines.append(line)

        with open(designators_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)


class ProcessThread(Thread):
    def __init__(self, wx, options, cli = None, openBrowser = True, nonInteractive = False):
        Thread.__init__(self)

        # prevent use of cli and graphical mode at the same time
        if (wx is None and cli is None) or (wx is not None and cli is not None):
            logging.error("Specify either graphical or cli use!")
            return
        
        if cli is not None:
            try:
                self.board = pcbnew.LoadBoard(cli)
            except Exception as e:
                logging.error("Fabrication Toolkit - Error" + str(e))
                return
        else:
            self.board = None
            
        self.process_manager = ProcessManager(self.board)
        self.wx = wx
        self.cli = cli
        self.options = options
        self.openBrowser = openBrowser
        self.nonInteractive = nonInteractive
        self.start()

    def expandTextVariables(self, string):
        board = self.board if self.board is not None else pcbnew.GetBoard()
        titleBlock = board.GetTitleBlock()

        titleBlockVars = {
            "ISSUE_DATE": titleBlock.GetDate(),
            "CURRENT_DATE": datetime.datetime.now().strftime('%Y-%m-%d'),
            "REVISION": titleBlock.GetRevision(),
            "TITLE": titleBlock.GetTitle(),
            "COMPANY": titleBlock.GetCompany(),
        }

        for comment_index in range(9):
            titleBlockVars[f"COMMENT{comment_index + 1}"] = titleBlock.GetComment(comment_index)

        for var, val in titleBlockVars.items():
            string = string.replace(f"${{{var}}}", val)

        if (hasattr(self.process_manager.board, "GetProject") and hasattr(pcbnew, "ExpandTextVars")):
            project = self.process_manager.board.GetProject()
            string = pcbnew.ExpandTextVars(string, project)

        return string


    def run(self):
        # initializing
        self.progress(0)

        temp_dir = tempfile.mkdtemp()
        temp_dir_gerber = temp_dir + "_g"
        os.makedirs(temp_dir_gerber)

        _, temp_file = tempfile.mkstemp()
        project_directory = os.path.dirname(self.process_manager.board.GetFileName())

        try:
            # Verify all zones are up-to-date
            self.progress(10)
            if (self.options[AUTO_FILL_OPT]):
                self.process_manager.update_zone_fills()

            # generate gerber
            self.progress(20)
            self.process_manager.generate_gerber(temp_dir_gerber, self.options[EXTRA_LAYERS], self.options[EXTEND_EDGE_CUT_OPT],
                                                 self.options[ALTERNATIVE_EDGE_CUT_OPT], self.options[ALL_ACTIVE_LAYERS_OPT])

            # generate drill file
            self.progress(30)
            self.process_manager.generate_drills(temp_dir_gerber)

            # generate netlist
            self.progress(40)
            self.process_manager.generate_netlist(temp_dir)

            # generate data tables
            self.progress(50)
            self.process_manager.generate_tables(temp_dir, self.options[AUTO_TRANSLATE_OPT], self.options[EXCLUDE_DNP_OPT])

            # generate pick and place file
            self.progress(60)
            self.process_manager.generate_positions(temp_dir)

            # generate BOM file and apply any custom Qty / BOM_Qty multipliers
            self.progress(70)
            self.process_manager.generate_bom(temp_dir)
            fix_multi_part_bom(temp_dir, self.process_manager.board)

            # generate production archive
            self.progress(85)
            temp_file = self.process_manager.generate_archive(temp_dir_gerber, temp_file)
            shutil.move(temp_file, temp_dir)
            shutil.rmtree(temp_dir_gerber)
            temp_file = os.path.join(temp_dir, os.path.basename(temp_file))
        except Exception as e:
            if self.wx is None:
                logging.error("Fabrication Toolkit - Error" + str(e))
            else:
                wx.MessageBox(str(e), "Fabrication Toolkit - Error", wx.OK | wx.ICON_ERROR)
            self.progress(-1)
            return

        # progress bar done animation
        read_so_far = 0
        total_size = os.path.getsize(temp_file)
        with open(temp_file, 'rb') as file:
            while True:
                data = file.read(10)
                if not data:
                    break
                read_so_far += len(data)
                percent = read_so_far * 1e2 / total_size
                self.progress(85 + percent / 8)

        # generate gerber name
        title_block = self.process_manager.board.GetTitleBlock()
        title = title_block.GetTitle()
        revision = title_block.GetRevision()
        company = title_block.GetCompany()
        file_date = title_block.GetDate()

        if (hasattr(self.process_manager.board, "GetProject") and hasattr(pcbnew, "ExpandTextVars")):
            project = self.process_manager.board.GetProject()
            title = pcbnew.ExpandTextVars(title, project)
            revision = pcbnew.ExpandTextVars(revision, project)
            company = pcbnew.ExpandTextVars(company, project)
            file_date = pcbnew.ExpandTextVars(file_date, project)

        # make output dir
        filename = os.path.splitext(os.path.basename(self.process_manager.board.GetFileName()))[0]
        output_path = os.path.join(project_directory, outputFolder)
        if not os.path.exists(output_path):
            os.makedirs(output_path)
        
        # rename gerber archive
        if self.options[ARCHIVE_NAME]:
            baseName = self.expandTextVariables(self.options[ARCHIVE_NAME])
        else:
            baseName = "{} {}".format(title or filename, revision or '')

        gerberArchiveName = ProcessManager.normalize_filename("_".join((baseName.strip() + '.zip').split()))
        os.rename(temp_file, os.path.join(temp_dir, gerberArchiveName))

        if self.options[ARCHIVE_NAME]:
            if os.path.exists(os.path.join(temp_dir, designatorsFileName)):
                os.rename(os.path.join(temp_dir, designatorsFileName), os.path.join(temp_dir, ProcessManager.normalize_filename("_".join((baseName.strip() + '_designators.csv').split()))))
            if os.path.exists(os.path.join(temp_dir, placementFileName)):
                os.rename(os.path.join(temp_dir, placementFileName), os.path.join(temp_dir, ProcessManager.normalize_filename("_".join((baseName.strip() + '_positions.csv').split()))))
            if os.path.exists(os.path.join(temp_dir, bomFileName)):
                os.rename(os.path.join(temp_dir, bomFileName), os.path.join(temp_dir, ProcessManager.normalize_filename("_".join((baseName.strip() + '_bom.csv').split()))))

        # Make a backup as long as the BACKUP_OPT flag is set.
        if self.options[BACKUP_OPT]:
            timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H-%M-%S')
            backup_name = ProcessManager.normalize_filename("_".join(("{} {}".format(baseName, timestamp).strip()).split()))
            shutil.make_archive(os.path.join(output_path, 'backups', backup_name), 'zip', temp_dir)

        # copy to & open output dir
        try:
            shutil.copytree(temp_dir, output_path, dirs_exist_ok=True)
            if self.openBrowser:
                webbrowser.open("file://%s" % (output_path))
            shutil.rmtree(temp_dir)
        except Exception as e:
            if self.openBrowser:
                webbrowser.open("file://%s" % (temp_dir))

        if self.wx is None: 
            self.progress(100)
        else:
            self.progress(-1)

    def progress(self, percent):
        if self.wx is None:
            if not self.nonInteractive:
                print_cli_progress_bar(percent, prefix = 'Progress:', suffix = 'Complete', length = 50)
        else:
            wx.PostEvent(self.wx, StatusEvent(percent))
