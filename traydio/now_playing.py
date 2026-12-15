"""A compositor-managed, desktop-themed now-playing view."""

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QPushButton, QSlider, QStyle, QVBoxLayout,
)


class NowPlayingDialog(QDialog):
    volume_changed = pyqtSignal(int)
    playback_requested = pyqtSignal()
    mute_requested = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Now Playing - Traydio")
        self.setWindowIcon(QIcon.fromTheme("audio-radio"))
        self.setMinimumWidth(320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        self.station = QLabel()
        self.station.setTextFormat(Qt.TextFormat.PlainText)
        self.station.setWordWrap(True)
        self.station.setMaximumWidth(320)
        self.station.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.station)
        self.cover = QLabel()
        self.cover.setFixedSize(224, 224)
        self.cover.setAccessibleName("Album artwork")
        layout.addWidget(self.cover, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.title = QLabel()
        font = self.title.font()
        font.setPointSize(font.pointSize() + 4)
        font.setBold(True)
        self.title.setFont(font)
        self.artist = QLabel()
        self.album = QLabel()
        for label in (self.title, self.artist, self.album):
            label.setMaximumWidth(320)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(label)
        self.artwork_status = QLabel()
        self.artwork_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.artwork_status)
        self.play_button = QPushButton()
        self.play_button.clicked.connect(self.playback_requested.emit)
        layout.addWidget(self.play_button)
        volume_row = QHBoxLayout()
        self.mute_button = QPushButton()
        self.mute_button.clicked.connect(self.mute_requested.emit)
        volume_row.addWidget(self.mute_button)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setAccessibleName("Playback volume")
        self.slider.valueChanged.connect(self.volume_changed.emit)
        volume_row.addWidget(self.slider, 1)
        self.volume_label = QLabel()
        volume_row.addWidget(self.volume_label)
        layout.addLayout(volume_row)
        self.set_artwork(QPixmap(), "No artwork")

    def set_track(self, station, metadata, playing):
        self.station.setText(station or "Traydio")
        self.title.setText(metadata.get("title") or ("Live radio" if playing else "Not playing"))
        self.artist.setText(metadata.get("artist", ""))
        self.album.setText(metadata.get("album", ""))
        self.album.setVisible(bool(metadata.get("album")))
        self.play_button.setText("Stop playback" if playing else "Play")
        self.play_button.setIcon(QIcon.fromTheme("media-playback-stop" if playing else "media-playback-start"))

    def set_volume(self, value):
        blocked = self.slider.blockSignals(True)
        self.slider.setValue(value)
        self.slider.blockSignals(blocked)
        self.volume_label.setText(f"{value}%")
        self.mute_button.setText("Unmute" if value == 0 else "Mute")
        self.mute_button.setIcon(QIcon.fromTheme("audio-volume-muted" if value == 0 else "audio-volume-high"))

    def set_artwork(self, pixmap, status):
        if pixmap.isNull():
            pixmap = QPixmap(self.cover.size())
            pixmap.fill(self.palette().alternateBase().color())
            painter = QPainter(pixmap)
            icon = QIcon.fromTheme("audio-radio", self.style().standardIcon(QStyle.StandardPixmap.SP_MediaVolume))
            icon.paint(painter, 64, 64, 96, 96)
            painter.end()
        else:
            pixmap = pixmap.scaled(
                self.cover.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        self.cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover.setPixmap(pixmap)
        self.artwork_status.setText(status)
