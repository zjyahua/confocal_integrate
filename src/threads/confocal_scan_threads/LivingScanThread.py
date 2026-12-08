"""
This Thread used for confocal scanning part
"""
import time

from PyQt5 import QtCore
import numpy as np

class LivingScanThread(QtCore.QThread):
    data_update = QtCore.pyqtSignal(object)
    status_update = QtCore.pyqtSignal(str)
    error_occurred = QtCore.pyqtSignal(str)

    def __init__(self, hardware=None, parent=None):
        super().__init__(parent)  # Inherit the init method of parent class
        self._hardware = hardware
        self.running = False