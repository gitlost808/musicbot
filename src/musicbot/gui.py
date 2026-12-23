"""Qt window: server settings, PC audio or a queue of files/URLs, volume, level meter."""

from __future__ import annotations

import functools
import logging
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QDragEnterEvent, QDropEvent, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSlider,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from musicbot.appcapture import APP_PREFIX, AppCapture, list_apps
from musicbot.audio import PulseCapture, create_virtual_sink, list_sources
from musicbot.certs import ensure_certificate
from musicbot.chat import ChatControl
from musicbot.media import COOKIE_BROWSERS, QueueItem, is_url, resolve
from musicbot.playlist import Playlist
from musicbot.streamer import DEFAULT_BITRATE_KBPS, ServerConfig, State, Streamer

BITRATES_KBPS = (64, 96, 128, 192, 256)


class _Bridge(QObject):
    """Moves Streamer callbacks from worker threads onto the Qt thread."""
    state = Signal(object)
    message = Signal(str)
    playlist = Signal()
    settings = Signal()  # volume/repeat changed from chat


class _LogToWindow(logging.Handler):
    """Shows library log messages (e.g. yt-dlp cookie fallbacks) in the window's log."""

    def __init__(self, emit) -> None:
        super().__init__(logging.INFO)
        self._emit = emit

    def emit(self, record: logging.LogRecord) -> None:
        self._emit(record.getMessage())


class _SourceCombo(QComboBox):
    """Refreshes its entries each time it opens, so newly playing apps show up."""
    about_to_open = Signal()

    def showPopup(self) -> None:
        self.about_to_open.emit()
        super().showPopup()


class _QueueList(QListWidget):
    """Queue view that accepts files and links dropped from other apps."""
    dropped = Signal(list)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

    def dragEnterEvent(self, e: QDragEnterEvent) -> None:
        if e.mimeData().hasUrls() or e.mimeData().hasText():
            e.acceptProposedAction()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, e: QDropEvent) -> None:
        md = e.mimeData()
        if md.hasUrls():
            locations = [u.toLocalFile() if u.isLocalFile() else u.toString() for u in md.urls()]
        else:
            locations = md.text().split()
        self.dropped.emit([loc for loc in locations if loc])
        e.acceptProposedAction()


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
        self.bridge.playlist.connect(self._refresh_queue)
        self.streamer = Streamer(
            on_state=self.bridge.state.emit,
            on_message=self.bridge.message.emit,
            on_level=self._store_peak,
        )
        self.playlist = Playlist(self.streamer, on_change=self.bridge.playlist.emit)
        self.bridge.settings.connect(self._sync_settings_from_chat)
        self.chat = ChatControl(
            self.streamer, self.playlist, on_settings=self.bridge.settings.emit,
            # a chat !play mustn't cut off PC audio that's being streamed
            may_autostart=lambda: not isinstance(self.streamer.current_input, (PulseCapture, AppCapture)),
        )
        self._fresh_connection = False
        lib_log = logging.getLogger("musicbot")
        lib_log.setLevel(logging.INFO)
        lib_log.addHandler(_LogToWindow(self.bridge.message.emit))

        self._build_ui()
        self._load_settings()
        self._refresh_queue()
        self.refresh_sources()
        self._on_state(State.DISCONNECTED)

        self._meter_timer = QTimer(self, interval=50, timeout=self._update_meter)
        self._meter_timer.start()
        self._reported_link_error: str | None = None
        self._link_timer = QTimer(self, interval=1000, timeout=self._check_link_error)
        self._link_timer.start()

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
        self.chat_enabled = QCheckBox("Let people control the bot with !commands (send !help)")
        self.chat_enabled.toggled.connect(self._on_chat_settings)
        self.chat_admins = QLineEdit(placeholderText="everyone, or registered users: alice, bob")
        self.chat_admins.setToolTip(
            "Only these registered Mumble users may control the bot from chat.\n"
            "Anyone can still use !queue, !now and !help."
        )
        self.chat_admins.editingFinished.connect(self._on_chat_settings)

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
        server_form.addRow("Chat", self.chat_enabled)
        server_form.addRow("Allowed", self.chat_admins)
        server_form.addRow(self.connect_btn)
        server_box = QGroupBox("Mumble server")
        server_box.setLayout(server_form)

        tabs = QTabWidget()
        tabs.addTab(self._build_pc_tab(), "PC audio")
        tabs.addTab(self._build_queue_tab(), "Files && URLs")

        self.volume = QSlider(Qt.Orientation.Horizontal, minimum=0, maximum=200, value=100)
        self.volume_label = QLabel()
        self.volume.valueChanged.connect(self._on_volume)
        volume_row = QHBoxLayout()
        volume_row.addWidget(self.volume, 1)
        volume_row.addWidget(self.volume_label)

        self.meter = QProgressBar(minimum=0, maximum=1000, textVisible=False)
        self.meter.setFixedHeight(12)
        self.now_playing = QLabel()
        self.now_playing.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        audio_form = QFormLayout()
        audio_form.addRow(tabs)
        audio_form.addRow("Volume", volume_row)
        audio_form.addRow("Level", self.meter)
        audio_form.addRow("Playing", self.now_playing)
        audio_box = QGroupBox("Audio")
        audio_box.setLayout(audio_form)

        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(500)

        layout = QVBoxLayout()
        layout.addWidget(server_box)
        layout.addWidget(audio_box, 3)
        layout.addWidget(self.log, 1)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)
        self.resize(560, 820)

    def _build_pc_tab(self) -> QWidget:
        self.source = _SourceCombo()
        self.source.about_to_open.connect(lambda: self.refresh_sources())
        self.source.setToolTip("Apps (only their sound), your outputs (everything you hear) or inputs.")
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
        self.pc_btn = QPushButton(clicked=self._toggle_pc_audio)

        form = QFormLayout()
        form.addRow("Source", source_row)
        form.addRow("", sink_btn)
        form.addRow(self.pc_btn)
        tab = QWidget()
        tab.setLayout(form)
        return tab

    def _build_queue_tab(self) -> QWidget:
        self.queue = _QueueList()
        self.queue.setToolTip("Drop files or links here. Double-click to play.")
        self.queue.dropped.connect(self._add_locations)
        self.queue.itemDoubleClicked.connect(lambda item: self._play(self.queue.row(item)))

        self.url = QLineEdit(placeholderText="Stream or page URL (radio, YouTube, SoundCloud…)")
        self.url.returnPressed.connect(self._add_url)
        add_row = QHBoxLayout()
        add_row.addWidget(QPushButton("Add files…", clicked=self._add_files))
        add_row.addWidget(self.url, 1)
        add_row.addWidget(QPushButton("Add URL", clicked=self._add_url))

        self.play_btn = QPushButton("Play", clicked=lambda: self._play(None))
        self.skip_btn = QPushButton("Skip", clicked=self.playlist.next)
        self.stop_btn = QPushButton("Stop", clicked=self.playlist.stop)
        self.repeat = QCheckBox("Repeat")
        self.repeat.toggled.connect(lambda on: setattr(self.playlist, "repeat", on))
        controls = QHBoxLayout()
        for w in (self.play_btn, self.skip_btn, self.stop_btn):
            controls.addWidget(w)
        controls.addWidget(self.repeat)
        controls.addStretch(1)
        controls.addWidget(QPushButton("Remove", clicked=self._remove_selected))
        controls.addWidget(QPushButton("Clear", clicked=self.playlist.clear))

        self.cookies = QComboBox()
        self.cookies.addItem("Off", "")
        for browser in COOKIE_BROWSERS:
            self.cookies.addItem(browser.capitalize(), browser)
        self.cookies.setToolTip(
            "Lets yt-dlp use your logins from this browser, e.g. to get past YouTube's\n"
            "\"confirm you're not a bot\". Cookies are read locally and only sent to the\n"
            "site they belong to. Falls back to no cookies if they can't be read."
        )
        self.cookies.currentIndexChanged.connect(self._on_cookies)
        cookie_row = QHBoxLayout()
        cookie_row.addWidget(QLabel("Browser cookies for page URLs"))
        cookie_row.addWidget(self.cookies)
        cookie_row.addStretch(1)

        layout = QVBoxLayout()
        layout.addWidget(self.queue, 1)
        layout.addLayout(add_row)
        layout.addLayout(controls)
        layout.addLayout(cookie_row)
        tab = QWidget()
        tab.setLayout(layout)
        return tab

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
        self.repeat.setChecked(s.value("repeat", False, bool))
        self.chat_enabled.setChecked(s.value("chat_enabled", True, bool))
        self.chat_admins.setText(s.value("chat_admins", "", str))
        self._on_chat_settings()
        self.cookies.setCurrentIndex(max(self.cookies.findData(s.value("cookies_browser", "firefox", str)), 0))
        self._on_cookies()
        for location in s.value("queue", [], list) or []:
            self.playlist.add(QueueItem(location))

    def _save_settings(self) -> None:
        s = self.settings
        s.setValue("host", self.host.text().strip())
        s.setValue("port", self.port.value())
        s.setValue("username", self.username.text().strip())
        s.setValue("channel", self.channel.text().strip())
        s.setValue("volume", self.volume.value())
        s.setValue("bitrate", self.bitrate.currentData())
        s.setValue("repeat", self.repeat.isChecked())
        s.setValue("cookies_browser", self.cookies.currentData())
        s.setValue("chat_enabled", self.chat_enabled.isChecked())
        s.setValue("chat_admins", self.chat_admins.text().strip())
        s.setValue("queue", [item.location for item in self.playlist.items])
        if self.source.currentData():
            s.setValue("source", self.source.currentData())

    # --- actions --------------------------------------------------------

    def refresh_sources(self, select: str | None = None) -> None:
        wanted = select or self.source.currentData() or self.settings.value("source", "", str)
        self.source.clear()
        try:
            apps = list_apps()
        except (OSError, subprocess.CalledProcessError, ValueError) as e:
            self._log(f"Could not list applications (is pw-dump installed?): {e}")
            apps = []
        for app in apps:
            self.source.addItem(app.label, app.source_name)
        if wanted.startswith(APP_PREFIX) and self.source.findData(wanted) < 0:
            # keep a remembered app selectable while it isn't playing
            self.source.addItem(f"{wanted[len(APP_PREFIX):]}  [app, not playing]", wanted)
        if self.source.count():
            self.source.insertSeparator(self.source.count())
        try:
            sources = list_sources()
        except (OSError, subprocess.CalledProcessError) as e:
            self._log(f"Could not list audio sources (is pactl installed?): {e}")
            sources = []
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
        self._fresh_connection = True
        self.streamer.connect(ServerConfig(
            host=host, port=self.port.value(),
            username=self.username.text().strip() or "musicbot",
            password=self.password.text(), channel=self.channel.text().strip(),
            certfile=str(cert), keyfile=str(key), bitrate_kbps=self.bitrate.currentData(),
        ))

    def _toggle_pc_audio(self) -> None:
        if isinstance(self.streamer.current_input, (PulseCapture, AppCapture)):
            self.streamer.stop_stream()
            return
        name = self.source.currentData()
        if not name:
            QMessageBox.warning(self, "Musicbot", "Pick an audio source.")
            return
        self._save_settings()
        self.playlist.stop()
        try:
            if name.startswith(APP_PREFIX):
                self.streamer.start_stream(AppCapture(name[len(APP_PREFIX):]))
            else:
                self.streamer.start_stream(PulseCapture(name, label=self.source.currentText()))
        except OSError as e:
            self._log(f"Could not start capture (are parec and pw-record installed?): {e}")

    def _add_locations(self, locations: list[str]) -> None:
        for location in locations:
            self.playlist.add(QueueItem(location))

    def _add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add audio files", self.settings.value("last_dir", "", str),
            "Audio (*.mp3 *.flac *.ogg *.opus *.wav *.m4a *.aac *.wma *.mka *.webm *.mp4 *.mkv);;All files (*)",
        )
        if files:
            self.settings.setValue("last_dir", str(Path(files[0]).parent))
            self._add_locations(files)

    def _add_url(self) -> None:
        url = self.url.text().strip()
        if not is_url(url):
            QMessageBox.warning(self, "Musicbot", "Enter an http(s) URL.")
            return
        self.playlist.add(QueueItem(url))
        self.url.clear()

    def _remove_selected(self) -> None:
        row = self.queue.currentRow()
        if row >= 0:
            self.playlist.remove(row)

    def _play(self, row: int | None) -> None:
        if row is None:
            row = self.queue.currentRow()
            if row < 0:
                row = 0
        if not self.playlist.items:
            QMessageBox.information(self, "Musicbot", "Add files or URLs to the queue first.")
            return
        self.playlist.play(row)

    def _on_chat_settings(self, *_) -> None:
        self.chat.enabled = self.chat_enabled.isChecked()
        self.chat.admins = {a.strip() for a in self.chat_admins.text().split(",") if a.strip()}
        self.chat_admins.setEnabled(self.chat.enabled)
        if self.streamer.state in (State.CONNECTED, State.STREAMING):
            self._update_comment()

    def _update_comment(self) -> None:
        self.streamer.set_comment(
            f"I play music. Send <b>{self.chat.prefix}help</b>" if self.chat.enabled else ""
        )

    def _sync_settings_from_chat(self) -> None:
        self.volume.setValue(round(self.streamer.gain * 100))
        self.repeat.setChecked(self.playlist.repeat)

    def _on_cookies(self, *_) -> None:
        self.playlist.resolver = functools.partial(
            resolve, cookies_from_browser=self.cookies.currentData() or None
        )

    def _on_volume(self, value: int) -> None:
        self.streamer.gain = value / 100
        self.volume_label.setText(f"{value}%")

    # --- callbacks ------------------------------------------------------

    def _on_state(self, state: State) -> None:
        disconnected = state is State.DISCONNECTED
        if disconnected and self.playlist.playing:
            self.playlist.stop()
        if state is State.CONNECTED and self._fresh_connection:
            self._fresh_connection = False
            self._update_comment()
        for w in (self.host, self.port, self.username, self.password, self.channel, self.bitrate):
            w.setEnabled(disconnected)
        self.connect_btn.setText({
            State.DISCONNECTED: "Connect",
            State.CONNECTING: "Cancel",
        }.get(state, "Disconnect"))
        self.statusBar().showMessage(state.value.capitalize())
        self._update_controls()

    def _update_controls(self) -> None:
        connected = self.streamer.state in (State.CONNECTED, State.STREAMING)
        pc_live = isinstance(self.streamer.current_input, (PulseCapture, AppCapture))
        self.pc_btn.setEnabled(connected)
        self.pc_btn.setText("Stop PC audio" if pc_live else "Stream PC audio")
        self.play_btn.setEnabled(connected)
        self.skip_btn.setEnabled(self.playlist.playing)
        self.stop_btn.setEnabled(self.playlist.playing)
        audio = self.streamer.current_input
        self.now_playing.setText(audio.label if audio else "—")

    def _refresh_queue(self) -> None:
        selected = self.queue.currentRow()
        self.queue.clear()
        for i, item in enumerate(self.playlist.items):
            row = QListWidgetItem(("▶ " if i == self.playlist.current else "") + item.title)
            row.setToolTip(item.location)
            if i == self.playlist.current:
                font = QFont(row.font())
                font.setBold(True)
                row.setFont(font)
            self.queue.addItem(row)
        if 0 <= selected < self.queue.count():
            self.queue.setCurrentRow(selected)
        self._update_controls()

    def _check_link_error(self) -> None:
        audio = self.streamer.current_input
        error = audio.link_error if isinstance(audio, AppCapture) else None
        if error and error != self._reported_link_error:
            self._log(f"Could not connect to {audio.app_name}: {error}")
        self._reported_link_error = error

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
        self.playlist.stop()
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
