import os
import shutil
import tempfile
import time
import webbrowser
import datetime
import logging
from threading import Thread

from kipy import KiCad
from kipy.errors import ApiError, ConnectionError as KiCadConnectionError
from kipy.server import KiCadServer

from .process import ProcessManager
from .config import *
from .options import *
from .utils import find_kicad_cli_executable, get_board_file_path, print_cli_progress_bar


class ProcessThread(Thread):
    def __init__(self, wx_window, options, kicad=None, board=None, cli=None, openBrowser=True, nonInteractive=False):
        Thread.__init__(self)

        # prevent use of cli and graphical mode at the same time
        if (wx_window is None and cli is None) or (wx_window is not None and cli is not None):
            logging.error("Specify either graphical or cli use!")
            return

        self.wx = wx_window
        self.cli = cli
        self.kicad = kicad
        self.board = board
        self.options = options
        self.openBrowser = openBrowser
        self.nonInteractive = nonInteractive
        self._server = None
        self.kicad_cli = None
        self.start()

    def _wait_for_server_ready(self, server, timeout_s=15.0):
        """Wait for kicad-cli api-server to respond to ping (works around kipy 0.9.3 probe.close() bug)."""
        deadline = time.monotonic() + timeout_s
        last_error = None
        while time.monotonic() < deadline:
            if server._process is not None and server._process.poll() is not None:
                break
            try:
                client = KiCad(socket_path=server.socket_url, timeout_ms=500)
                client.ping()
                return client
            except (ApiError, KiCadConnectionError, Exception) as e:
                last_error = e
                time.sleep(0.1)
        raise RuntimeError(f"Timed out waiting for kicad-cli api-server: {last_error}")

    def _connect_board(self):
        if self.cli is not None:
            self.kicad_cli = find_kicad_cli_executable()
            board_abs_path = os.path.abspath(self.cli)
            self._server = KiCadServer(self.kicad_cli, file_path=board_abs_path)
            self._server.start()
            self.kicad = self._wait_for_server_ready(self._server)
            self.board = self.kicad.get_board()
        else:
            if self.kicad is None:
                self.kicad = KiCad()
            if self.board is None:
                self.board = self.kicad.get_board()
            self.kicad_cli = find_kicad_cli_executable(self.kicad)

    def _show_error(self, message):
        if self.wx is None:
            logging.error("Fabrication Toolkit - Error: %s", message)
        else:
            import wx
            wx.CallAfter(wx.MessageBox, str(message), "Fabrication Toolkit - Error", wx.OK | wx.ICON_ERROR)

    def expandTextVariables(self, string):
        title_block = self.board.get_title_block_info()
        comments = title_block.comments

        titleBlockVars = {
            "ISSUE_DATE": title_block.date,
            "CURRENT_DATE": datetime.datetime.now().strftime('%Y-%m-%d'),
            "REVISION": title_block.revision,
            "TITLE": title_block.title,
            "COMPANY": title_block.company,
        }

        for comment_index in range(1, 10):
            titleBlockVars[f"COMMENT{comment_index}"] = comments.get(comment_index, "")

        for var, val in titleBlockVars.items():
            string = string.replace(f"${{{var}}}", val)

        string = self.board.expand_text_variables(string)
        return string

    def run(self):
        # initializing
        self.progress(0)

        process_manager = None
        temp_dir = None
        temp_dir_gerber = None

        try:
            self._connect_board()
            process_manager = ProcessManager(self.board, kicad=self.kicad, kicad_cli=self.kicad_cli)

            temp_dir = tempfile.mkdtemp()
            temp_dir_gerber = temp_dir + "_g"
            os.makedirs(temp_dir_gerber)

            fd, temp_file = tempfile.mkstemp()
            os.close(fd)

            board_file_path = get_board_file_path(self.board)
            project_directory = os.path.dirname(board_file_path)

            # Verify all zones are up-to-date
            self.progress(10)
            if self.options[AUTO_FILL_OPT]:
                process_manager.update_zone_fills()

            # generate gerber
            self.progress(20)
            process_manager.generate_gerber(
                temp_dir_gerber,
                self.options[EXTRA_LAYERS],
                self.options[EXTEND_EDGE_CUT_OPT],
                self.options[ALTERNATIVE_EDGE_CUT_OPT],
                self.options[ALL_ACTIVE_LAYERS_OPT],
            )

            # generate drill file
            self.progress(30)
            process_manager.generate_drills(temp_dir_gerber)

            # generate netlist
            self.progress(40)
            process_manager.generate_netlist(temp_dir)

            # generate data tables
            self.progress(50)
            process_manager.generate_tables(temp_dir, self.options[AUTO_TRANSLATE_OPT], self.options[EXCLUDE_DNP_OPT])

            # generate pick and place file
            self.progress(60)
            process_manager.generate_positions(temp_dir)

            # generate BOM file
            self.progress(70)
            process_manager.generate_bom(temp_dir)

            # generate production archive
            self.progress(85)
            temp_file = process_manager.generate_archive(temp_dir_gerber, temp_file)
            shutil.move(temp_file, temp_dir)
            shutil.rmtree(temp_dir_gerber)
            temp_dir_gerber = None
            temp_file = os.path.join(temp_dir, os.path.basename(temp_file))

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
            title_block = self.board.get_title_block_info()
            title = self.board.expand_text_variables(title_block.title)
            revision = self.board.expand_text_variables(title_block.revision)

            # make output dir
            filename = os.path.splitext(os.path.basename(board_file_path))[0]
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
                    os.rename(
                        os.path.join(temp_dir, designatorsFileName),
                        os.path.join(temp_dir, ProcessManager.normalize_filename("_".join((baseName.strip() + '_designators.csv').split()))),
                    )
                if os.path.exists(os.path.join(temp_dir, placementFileName)):
                    os.rename(
                        os.path.join(temp_dir, placementFileName),
                        os.path.join(temp_dir, ProcessManager.normalize_filename("_".join((baseName.strip() + '_positions.csv').split()))),
                    )
                if os.path.exists(os.path.join(temp_dir, bomFileName)):
                    os.rename(
                        os.path.join(temp_dir, bomFileName),
                        os.path.join(temp_dir, ProcessManager.normalize_filename("_".join((baseName.strip() + '_bom.csv').split()))),
                    )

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
                temp_dir = None
            except Exception:
                if self.openBrowser and temp_dir:
                    webbrowser.open("file://%s" % (temp_dir))

            if self.wx is None:
                self.progress(100)
            else:
                self.progress(-1)
        except Exception as e:
            self._show_error(e)
            if temp_dir_gerber and os.path.isdir(temp_dir_gerber):
                shutil.rmtree(temp_dir_gerber, ignore_errors=True)
            self.progress(-1)
        finally:
            if process_manager is not None:
                process_manager.cleanup_snapshot()
            if self._server is not None:
                self._server.stop()
                self._server = None

    def progress(self, percent):
        if self.wx is None:
            if not self.nonInteractive:
                print_cli_progress_bar(percent, prefix='Progress:', suffix='Complete', length=50)
        else:
            import wx
            from .events import StatusEvent
            wx.PostEvent(self.wx, StatusEvent(percent))
