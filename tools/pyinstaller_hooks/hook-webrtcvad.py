"""The Windows wheel exports webrtcvad but uses its own distribution name."""
from PyInstaller.utils.hooks import copy_metadata


datas = copy_metadata('webrtcvad-wheels')
