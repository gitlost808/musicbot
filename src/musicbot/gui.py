"""Qt window: server settings, source picker, volume, level meter, start/stop."""

from __future__ import annotations

import subprocess
import sys

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSlider, QSpinBox, QVBoxLayout, QWidget,
)

from musicbot.audio import create_virtual_sink, list_sources
from musicbot.certs import ensure_certificate
from musicbot.streamer import DEFAULT_BITRATE_KBPS, ServerConfig, State, Streamer

BITRATES_KBPS = (64, 96, 128, 192, 256)


class _Bridge(QObject):
    """Moves Streamer callbacks from worker threads onto the Qt thread."""
    state = Signal(object)
    message = Signal(str)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Musicbot – stream audio to Mumble")
        self.settings = QSettings("musicbot", "musicbot")
        self._peak = 0.0
        self._shown_level = 0.0

        self.bridge = _Bridge()
        self.bridge.state.connect(self._on_state)
        self.bridge.message.connect(self._log)
        self.streamer = Streamer(
            on_state=self.bridge.state.emit,
            on_message=self.bridge.message.emit,
            on_level=self._store_peak,
        )

        self._build_ui()
        self._load_settings()
        self.refresh_sources()
        self._on_state(State.DISCONNECTED)

        self._meter_timer = QTimer(self, interval=50, timeout=self._update_meter)
        self._meter_timer.start()

    # --- layout ---------------------------------------------------------

    def _build_ui(self) -> None:
        self.host = QLineEdit(placeholderText="mumble.example.org")
        self.port = QSpinBox(minimum=1, maximum=65535, value=64738)
        self.username = QLineEdit(placeholderText="musicbot")
        self.password = QLineEdit(echoMode=QLineEdit.EchoMode.Password,
                                  placeholderText="optional, not saved")
        self.channel = QLineEdit(placeholderText="optional, e.g. Music or Games/Music")
        self.bitrate = QComboBox()
        for kbps in BITRATES_KBPS:
            self.bitrate.addItem(f"{kbps} kbit/s", kbps)
        self.bitrate.setToolTip("Upper bound; lowered automatically to fit the server's limit.")
        self.connect_btn = QPushButton(clicked=self._toggle_connection)

        server_form = QFormLayout()
        host_row = QHBoxLayout()
        host_row.addWidget(self.host, 1)
        host_row.addWidget(QLabel("Port"))
        host_row.addWidget(self.port)
        server_form.addRow("Server", host_row)
        server_form.addRow("Username", self.username)
        server_form.addRow("Password", self.password)
        server_form.addRow("Channel", self.channel)
        server_form.addRow("Bitrate", self.bitrate)
        server_form.addRow(self.connect_btn)
        server_box = QGroupBox("Mumble server")
        server_box.setLayout(server_form)

        self.source = QComboBox()
        self.source.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        refresh_btn = QPushButton("Refresh", clicked=lambda: self.refresh_sources())
        sink_btn = QPushButton("Create “Musicbot” output", clicked=self._create_sink)
        sink_btn.setToolTip(
            "Adds a virtual audio output called Musicbot. Send any app's playback to it\n"
            "(e.g. in pavucontrol) to stream only that app, not your whole desktop."
        )
        source_row = QHBoxLayout()
        source_row.addWidget(self.source, 1)
        source_row.addWidget(refresh_btn)

        self.volume = QSlider(Qt.Orientation.Horizontal, minimum=0, maximum=200, value=100)
        self.volume_label = QLabel()
        self.volume.valueChanged.connect(self._on_volume)
        volume_row = QHBoxLayout()
        volume_row.addWidget(self.volume, 1)
        volume_row.addWidget(self.volume_label)

        self.meter = QProgressBar(minimum=0, maximum=1000, textVisible=False)
        self.meter.setFixedHeight(12)
        self.stream_btn = QPushButton(clicked=self._toggle_stream)

        audio_form = QFormLayout()
        audio_form.addRow("Source", source_row)
        audio_form.addRow("", sink_btn)
        audio_form.addRow("Volume", volume_row)
        audio_form.addRow("Level", self.meter)
        audio_form.addRow(self.stream_btn)
        audio_box = QGroupBox("Audio")
        audio_box.setLayout(audio_form)

        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(500)

        layout = QVBoxLayout()
        layout.addWidget(server_box)
        layout.addWidget(audio_box)
        layout.addWidget(self.log, 1)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)
        self.resize(520, 600)

    # --- settings -------------------------------------------------------

    def _load_settings(self) -> None:
        s = self.settings
        self.host.setText(s.value("host", "", str))
        self.port.setValue(s.value("port", 64738, int))
        self.username.setText(s.value("username", "musicbot", str))
        self.channel.setText(s.value("channel", "", str))
        self.volume.setValue(s.value("volume", 100, int))
        index = self.bitrate.findData(s.value("bitrate", DEFAULT_BITRATE_KBPS, int))
        self.bitrate.setCurrentIndex(max(index, 0))
        self._on_volume(self.volume.value())

    def _save_settings(self) -> None:
        s = self.settings
        s.setValue("host", self.host.text().strip())
        s.setValue("port", self.port.value())
        s.setValue("username", self.username.text().strip())
        s.setValue("channel", self.channel.text().strip())
        s.setValue("volume", self.volume.value())
        s.setValue("bitrate", self.bitrate.currentData())
        if self.source.currentData():
            s.setValue("source", self.source.currentData())

    # --- actions --------------------------------------------------------

    def refresh_sources(self, select: str | None = None) -> None:
        wanted = select or self.source.currentData() or self.settings.value("source", "", str)
        self.source.clear()
        try:
            sources = list_sources()
        except (OSError, subprocess.CalledProcessError) as e:
            self._log(f"Could not list audio sources (is pactl installed?): {e}")
            return
        for src in sources:
            self.source.addItem(src.label, src.name)
            self.source.setItemData(self.source.count() - 1, src.name, Qt.ItemDataRole.ToolTipRole)
        index = self.source.findData(wanted)
        if index >= 0:
            self.source.setCurrentIndex(index)

    def _create_sink(self) -> None:
        try:
            monitor = create_virtual_sink()
        except (OSError, subprocess.CalledProcessError) as e:
            self._log(f"Could not create virtual output: {e}")
            return
        self.refresh_sources(select=monitor)
        self._log("Created the “Musicbot” output. Route apps to it (e.g. with pavucontrol) "
                  "and stream its monitor, now selected above.")

    def _toggle_connection(self) -> None:
        if self.streamer.state is not State.DISCONNECTED:
            self.streamer.disconnect()
            return
        host = self.host.text().strip()
        if not host:
            QMessageBox.warning(self, "Musicbot", "Enter a server address.")
            return
        try:
            cert, key = ensure_certificate()
        except (OSError, subprocess.CalledProcessError) as e:
            self._log(f"Could not create a client certificate: {e}")
            return
        self._save_settings()
        self.streamer.connect(ServerConfig(
            host=host, port=self.port.value(),
            username=self.username.text().strip() or "musicbot",
            password=self.password.text(), channel=self.channel.text().strip(),
            certfile=str(cert), keyfile=str(key), bitrate_kbps=self.bitrate.currentData(),
        ))

    def _toggle_stream(self) -> None:
        if self.streamer.state is State.STREAMING:
            self.streamer.stop_stream()
            return
        name = self.source.currentData()
        if not name:
            QMessageBox.warning(self, "Musicbot", "Pick an audio source.")
            return
        self._save_settings()
        try:
            self.streamer.start_stream(name)
        except OSError as e:
            self._log(f"Could not start capture (is parec installed?): {e}")

    def _on_volume(self, value: int) -> None:
        self.streamer.gain = value / 100
        self.volume_label.setText(f"{value}%")

    # --- callbacks ------------------------------------------------------

    def _on_state(self, state: State) -> None:
        disconnected = state is State.DISCONNECTED
        for w in (self.host, self.port, self.username, self.password, self.channel, self.bitrate):
            w.setEnabled(disconnected)
        self.connect_btn.setText({
            State.DISCONNECTED: "Connect",
            State.CONNECTING: "Cancel",
        }.get(state, "Disconnect"))
        self.stream_btn.setEnabled(state in (State.CONNECTED, State.STREAMING))
        self.stream_btn.setText("Stop streaming" if state is State.STREAMING else "Start streaming")
        self.statusBar().showMessage(state.value.capitalize())

    def _log(self, text: str) -> None:
        self.log.appendPlainText(text)

    def _store_peak(self, peak: float) -> None:
        self._peak = max(self._peak, peak)  # read and reset by the meter timer

    def _update_meter(self) -> None:
        peak, self._peak = self._peak, 0.0
        self._shown_level = max(peak, self._shown_level * 0.8)  # fall off smoothly
        self.meter.setValue(int(self._shown_level * 1000))

    def closeEvent(self, event: QCloseEvent) -> None:
        self._save_settings()
        self.streamer.disconnect()
        super().closeEvent(event)


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("musicbot")
    app.setDesktopFileName("musicbot")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
