import json
import os
from kipy.board_types import Field
from kipy.server import find_kicad_cli
from kipy.util.board_layer import canonical_name
from .config import optionsFileName


def footprint_has_field(footprint, field_name):
    for item in footprint.texts_and_fields:
        if isinstance(item, Field) and item.name == field_name:
            return True
    return False


def footprint_get_field(footprint, field_name):
    for item in footprint.texts_and_fields:
        if isinstance(item, Field) and item.name == field_name:
            return item.text.value
    return ""


def get_board_file_path(board):
    doc = board.document
    board_filename = doc.board_filename
    if os.path.isabs(board_filename):
        return board_filename
    if doc.project.path:
        return os.path.join(doc.project.path, board_filename)
    return board_filename


def get_user_options_file_path(board):
    board_file_path = get_board_file_path(board)
    return os.path.join(os.path.dirname(board_file_path), optionsFileName)


def load_user_options(board, default_options):
    try:
        with open(get_user_options_file_path(board), 'r', encoding='utf-8') as f:
            user_options = json.load(f)
    except Exception:
        user_options = default_options

    # merge the user options with the default options
    options = default_options.copy()
    options.update(user_options)
    return options


def save_user_options(board, options):
    with open(get_user_options_file_path(board), 'w', encoding='utf-8') as f:
        json.dump(options, f)


def get_plot_plan(board, active_only=True):
    """Returns `(KiCad canonical name, BoardLayer enum, custom user name)` of all (active) layers of the given board."""
    layers = []
    layer_ids = board.get_enabled_layers() if active_only else list(board.get_enabled_layers())
    for layer_id in layer_ids:
        layer_std_name = canonical_name(layer_id)
        layer_name = board.get_layer_name(layer_id)
        layers.append((layer_std_name, layer_id, layer_name))
    return layers


def get_layer_names(board, active_only=True):
    """Returns a list of (active) layer names of the current board."""
    plot_plan = get_plot_plan(board, active_only)
    return [layer_info[2] for layer_info in plot_plan]


def find_kicad_cli_executable(kicad=None):
    """Locate the kicad-cli binary via the connected KiCad instance or platform search."""
    if kicad is not None:
        try:
            path = kicad.get_kicad_binary_path("kicad-cli")
            if path and os.path.isfile(path):
                return path
        except Exception:
            pass
    return find_kicad_cli()


def print_cli_progress_bar(percent, prefix='', suffix='', decimals=1, length=100, fill='█', printEnd="\r"):
    """
    Call in a loop to create terminal progress bar string
    @params:
        percent     - Required  : current percentage (Int)
        prefix      - Optional  : prefix string (Str)
        suffix      - Optional  : suffix string (Str)
        decimals    - Optional  : positive number of decimals in percent complete (Int)
        length      - Optional  : character length of bar (Int)
        fill        - Optional  : bar fill character (Str)
        printEnd    - Optional  : end character (e.g. "\r", "\r\n") (Str)
    """
    if percent == -1:
        percent = 0
    filledLength = int(length * (percent / 100))
    bar = fill * filledLength + '-' * (length - filledLength)
    percent2dec = "%.2f" % percent
    print(f'\r{prefix} |{bar}| {percent2dec}% {suffix}', end=printEnd)
    # Print New Line on Complete
    if percent == 100:
        print()
