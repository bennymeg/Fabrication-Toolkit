from kipy.proto.board.board_types_pb2 import BoardLayer

baseUrl = 'https://www.jlcpcb.com'

netlistFileName = 'netlist.ipc'
designatorsFileName = 'designators.csv'
placementFileName = 'positions.csv'
bomFileName = 'bom.csv'
gerberArchiveName = 'gerbers.zip'
outputFolder = 'production'
bomRowLimit = 200

optionsFileName = 'fabrication-toolkit-options.json'

standardLayers = [
    BoardLayer.BL_F_Cu, BoardLayer.BL_B_Cu,
    BoardLayer.BL_In1_Cu, BoardLayer.BL_In2_Cu, BoardLayer.BL_In3_Cu, BoardLayer.BL_In4_Cu, BoardLayer.BL_In5_Cu,
    BoardLayer.BL_In6_Cu, BoardLayer.BL_In7_Cu, BoardLayer.BL_In8_Cu, BoardLayer.BL_In9_Cu, BoardLayer.BL_In10_Cu,
    BoardLayer.BL_In11_Cu, BoardLayer.BL_In12_Cu, BoardLayer.BL_In13_Cu, BoardLayer.BL_In14_Cu, BoardLayer.BL_In15_Cu,
    BoardLayer.BL_In16_Cu, BoardLayer.BL_In17_Cu, BoardLayer.BL_In18_Cu, BoardLayer.BL_In19_Cu, BoardLayer.BL_In20_Cu,
    BoardLayer.BL_In21_Cu, BoardLayer.BL_In22_Cu, BoardLayer.BL_In23_Cu, BoardLayer.BL_In24_Cu, BoardLayer.BL_In25_Cu,
    BoardLayer.BL_In26_Cu, BoardLayer.BL_In27_Cu, BoardLayer.BL_In28_Cu, BoardLayer.BL_In29_Cu, BoardLayer.BL_In30_Cu,
    BoardLayer.BL_F_SilkS, BoardLayer.BL_B_SilkS,
    BoardLayer.BL_F_Mask, BoardLayer.BL_B_Mask,
    BoardLayer.BL_F_Paste, BoardLayer.BL_B_Paste,
    BoardLayer.BL_Edge_Cuts,
]
