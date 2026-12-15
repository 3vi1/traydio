#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Main application module for traydio.

This module contains the core application class that manages the system tray,
audio playback, and settings.
"""

import os
import json
import logging

from PyQt6.QtCore import QObject, Qt, pyqtSignal, QPoint
from PyQt6.QtWidgets import (
    QSystemTrayIcon, QMenu,
    QLabel, QMessageBox, QApplication, QDialog, QVBoxLayout
)
from PyQt6.QtGui import QIcon, QAction, QActionGroup, QPixmap

from traydio.audio import StreamPlayer
from traydio.settings import SettingsDialog
from traydio.config import CONFIG_DIR, CONFIG_FILE, DEFAULT_CONFIG, ensure_config
from traydio.artwork import ArtworkLoader
from traydio.now_playing import NowPlayingDialog

# Module-level logger configured lazily to avoid filesystem issues on import
logger = logging.getLogger(__name__)
LOGGING_CONFIGURED = False


class TraydioApp(QObject):
    """
    Main application class that handles the system tray icon, menu,
    settings management, and audio playback.
    """
    # Signals
    station_changed = pyqtSignal(str)
    metadata_changed = pyqtSignal(dict)
    recording_started = pyqtSignal(str)
    recording_stopped = pyqtSignal(str)
    
    def __init__(self):
        """Initialize the application."""
        super().__init__()
        ensure_config()
        self._configure_logging()

        # Load config
        self.config = self._load_config()
        self.current_station = self.config.get('last_station', '')
        self.playing = self.config.get('playing_on_startup', False)

        # Tray icon state
        self.tray_icon_state = "stopped" if not self.playing else "playing"

        self.current_metadata = {}
        self._unmuted_volume = self.config.get('volume', 1.0) or 0.8
        self.now_playing = NowPlayingDialog()
        self.now_playing.volume_changed.connect(self._on_volume_changed)
        self.now_playing.playback_requested.connect(self.toggle_playback)
        self.now_playing.mute_requested.connect(self._toggle_mute)
        self.artwork = ArtworkLoader(self)
        self.artwork.changed.connect(self._on_artwork_changed)

        # Set up audio player
        self.player = StreamPlayer(self.config)
        self.player.metadata_changed.connect(self._on_metadata_changed)
        self.player.stream_error.connect(self._on_stream_error)
        try:
            self.player.signals.part_flushed.connect(self._on_part_flushed)
            self.player.signals.cache_limit_warning.connect(self._on_cache_limit_warning)
        except Exception:
            pass
        self.player.set_volume(self.config.get('volume', 1.0))

        # Set up system tray icon
        self.setup_tray()
        self._sync_volume_controls()
        self._refresh_now_playing()

        # Connect signals
        self.station_changed.connect(self._on_station_changed)
        self.metadata_changed.connect(self._update_tooltip_and_notify)

        # Start playback if configured
        if self.playing and self.current_station:
            self._play_station(self.current_station)

    def _get_tray_icon(self, state=None):
        """
        Get QIcon for the given state (playing, stopped/paused) from config, fallback to default.
        """
        if state is None:
            state = self.tray_icon_state
        icon_path = self.config.get(f'tray_icon_{state}', "")
        if icon_path and os.path.isfile(icon_path):
            icon = QIcon(icon_path)
            if not icon.isNull():
                return icon
        # Fallback to default theme icon
        return QIcon.fromTheme("audio-radio")

    def _configure_logging(self):
        """Configure logging handlers once the config directory is available."""
        global LOGGING_CONFIGURED
        if LOGGING_CONFIGURED:
            return

        formatter = logging.Formatter(
            '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
        )
        log_path = os.path.join(CONFIG_DIR, 'traydio.log')

        try:
            file_handler = logging.FileHandler(log_path, encoding='utf-8')
        except OSError as exc:
            logger.warning("Unable to open log file '%s': %s", log_path, exc)
        else:
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)

        if not any(isinstance(handler, logging.StreamHandler) for handler in logger.handlers):
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(formatter)
            logger.addHandler(stream_handler)

        logger.setLevel(logging.INFO)
        LOGGING_CONFIGURED = True
    
    def setup_tray(self):
        """Set up the system tray icon and menu."""
        self.tray_icon = QSystemTrayIcon()
        self.tray_icon.setIcon(self._get_tray_icon())
        self.tray_icon.setToolTip("traydio")

        self.tray_menu = QMenu()
        self._build_menu()
        self.tray_icon.setContextMenu(self.tray_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)

    def _build_menu(self):
        """Build the system tray menu using QAction items compatible with Wayland."""
        self.now_playing_action = QAction(QIcon.fromTheme("audio-radio"), "Now Playing...", self.tray_menu)
        self.now_playing_action.triggered.connect(self._show_now_playing)
        self.tray_menu.addAction(self.now_playing_action)

        self.now_playing_text_action = QAction("Not playing", self.tray_menu)
        self.now_playing_text_action.setEnabled(False)
        self.tray_menu.addAction(self.now_playing_text_action)

        self.playback_action = QAction(self.tray_menu)
        self.playback_action.triggered.connect(self.toggle_playback)
        self.tray_menu.addAction(self.playback_action)

        # Plain actions also work when Plasma renders the menu over D-Bus.
        self.volume_menu = self.tray_menu.addMenu(QIcon.fromTheme("audio-volume-high"), self._current_volume_text())
        self.volume_down_action = self.volume_menu.addAction("Volume down (-5%)")
        self.volume_down_action.triggered.connect(lambda: self._adjust_volume(-5))
        self.volume_up_action = self.volume_menu.addAction("Volume up (+5%)")
        self.volume_up_action.triggered.connect(lambda: self._adjust_volume(5))
        self.mute_action = self.volume_menu.addAction("Mute")
        self.mute_action.setCheckable(True)
        self.mute_action.triggered.connect(self._toggle_mute)
        self.volume_menu.addSeparator()
        self.volume_presets = QActionGroup(self.volume_menu)
        for value in (0, 25, 50, 75, 100):
            action = self.volume_menu.addAction(f"{value}%")
            action.setCheckable(True)
            action.setData(value)
            self.volume_presets.addAction(action)
            action.triggered.connect(lambda checked, v=value: self._on_volume_changed(v))
        self.volume_menu.addSeparator()
        self.volume_menu.addAction("Volume slider / Now Playing...", self._show_now_playing)

        # Record toggle
        self.record_action = QAction("Record", self.tray_menu)
        self.record_action.setCheckable(True)
        self.record_action.setChecked(False)
        self.record_action.toggled.connect(self._on_record_action_toggled)
        self.tray_menu.addAction(self.record_action)

        self.tray_menu.addSeparator()

        # Stations (checkable list)
        self.station_actions = []
        self.station_separator = None

        # Settings and Quit
        self.settings_action = QAction(QIcon.fromTheme("configure"), "Settings", self.tray_menu)
        self.settings_action.triggered.connect(self._show_settings)
        self.tray_menu.addAction(self.settings_action)

        # About (inserted before Quit)
        self.about_action = QAction(QIcon.fromTheme("help-about"), "About", self.tray_menu)
        self.about_action.triggered.connect(self._show_about_dialog)

        self.quit_action = QAction(QIcon.fromTheme("application-exit"), "Quit", self.tray_menu)
        self.quit_action.triggered.connect(self._quit)
        # Insert About before Quit and then add Quit
        self.tray_menu.addAction(self.about_action)
        self.tray_menu.addAction(self.quit_action)

        self._add_station_menu_items()

    def _current_volume_text(self) -> str:
        pct = int(round(self.config.get('volume', 1.0) * 100))
        return f"Volume: {pct}%"
    
    def _add_station_menu_items(self):
        """Add station menu items to the tray menu."""
        # Clear existing station actions
        for action in self.station_actions:
            self.tray_menu.removeAction(action)
        self.station_actions.clear()
        
        # Check if we need to insert before settings or add to end
        settings_index = -1
        
        # Only look for settings_action if it has been defined already
        # (during initial setup, it won't be defined yet)
        if hasattr(self, 'settings_action'):
            for i, action in enumerate(self.tray_menu.actions()):
                if action == self.settings_action:
                    settings_index = i
                    break
                    
        # Determine if we should insert before Settings or add to end
        has_settings = settings_index >= 0
        
        # Remove existing trailing separator if present
        if hasattr(self, 'station_separator') and self.station_separator is not None:
            self.tray_menu.removeAction(self.station_separator)
            self.station_separator = None

        # Add stations from config
        if 'stations' in self.config and self.config['stations']:
            # Add stations before the Settings action to maintain menu structure
            for station in self.config['stations']:
                action = QAction(station['name'], self.tray_menu)
                action.setCheckable(True)
                action.setChecked(station['name'] == self.current_station)
                action.triggered.connect(lambda checked, s=station['name']: self._play_station(s))
                
                if has_settings:
                    # Insert before Settings (which might have a separator before it)
                    self.tray_menu.insertAction(self.settings_action, action)
                else:
                    # Fallback: add to end of menu
                    self.tray_menu.addAction(action)
                
                self.station_actions.append(action)
            
            if has_settings:
                self.station_separator = self.tray_menu.insertSeparator(self.settings_action)
        else:
            self.station_actions = []
    
    def _on_tray_activated(self, reason):
        """Handle tray icon activation."""
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, 
                      QSystemTrayIcon.ActivationReason.MiddleClick):
            # Left-click or Middle-click - toggle playback
            self.toggle_playback()

    def toggle_playback(self):
        """Toggle playback between play and stop.

        Public method so it can be triggered by D-Bus or UI actions.
        """
        if self.playing:
            self._stop_playback()
        else:
            if self.current_station:
                self._play_station(self.current_station)
            elif 'stations' in self.config and self.config['stations']:
                # If no current station but stations exist, play first one
                self._play_station(self.config['stations'][0]['name'])
    
    def _play_station(self, station_name):
        """
        Play the selected radio station.
        
        Args:
            station_name: Name of the station to play
        """
        logger.info(f"Playing station: {station_name}")
        
        # Find station in config
        station_data = None
        for station in self.config.get('stations', []):
            if station['name'] == station_name:
                station_data = station
                break
        
        if not station_data:
            logger.error(f"Station not found: {station_name}")
            return
        
        # Update current station and UI
        self.current_station = station_name
        self.current_metadata = {}
        self.artwork.clear()
        self._update_station_checked_state()
        
        # Play the station
        self.player.play_station(station_data)
        self.playing = True
        self._refresh_now_playing()

        # Update tray icon state and icon
        self.tray_icon_state = "playing"
        self.tray_icon.setIcon(self._get_tray_icon())
        self.tray_icon.setToolTip(f"traydio - {station_name}")
        
        # Update now playing label
        if hasattr(self, 'now_playing_text_action'):
            self.now_playing_text_action.setText(f"Loading {station_name}...")
        
        # Save current station to config
        self.config['last_station'] = station_name
        self._save_config()
        
        # Emit signal
        self.station_changed.emit(station_name)
    
    def _stop_playback(self):
        """Stop the current playback."""
        logger.info("Stopping playback")
        self.player.stop()
        self.playing = False
        self.current_metadata = {}
        self.artwork.clear()
        self._refresh_now_playing()
        self.tray_icon.setToolTip("traydio - Not playing")
        self.tray_icon_state = "stopped"
        self.tray_icon.setIcon(self._get_tray_icon())
        if hasattr(self, 'now_playing_text_action'):
            self.now_playing_text_action.setText("Not playing")
        
        # Update config
        self.config['playing_on_startup'] = False
        self._save_config()
    
    def _on_station_changed(self, station_name):
        """
        Handle station changed signal.
        
        Args:
            station_name: Name of the new station
        """
        self.current_station = station_name
    
    def _on_metadata_changed(self, metadata):
        """
        Handle metadata changed signal from player.
        
        Args:
            metadata: Dictionary of metadata from stream
        """
        if not self.playing:
            return
        self.current_metadata = metadata.copy()
        self._refresh_now_playing()
        self.artwork.update(metadata, self.config.get("online_artwork", False))

        # Update the metadata display
        title = metadata.get('title', '')
        artist = metadata.get('artist', '')
        
        if title:
            if artist:
                display_text = f"{artist} - {title}"
            else:
                display_text = title
            
            if hasattr(self, 'now_playing_text_action'):
                self.now_playing_text_action.setText(display_text)
        else:
            # Fall back to station name if no title
            if hasattr(self, 'now_playing_text_action'):
                self.now_playing_text_action.setText(self.current_station or "Not playing")
        
        # Emit signal
        self.metadata_changed.emit(metadata)
    
    def _update_tooltip_and_notify(self, metadata):
        """
        Update tooltip and send notification.
        
        Args:
            metadata: Dictionary of metadata from stream
        """
        title = metadata.get('title', '')
        artist = metadata.get('artist', '')
        
        # Update tooltip
        if title:
            if artist:
                tooltip = f"{artist} - {title}"
            else:
                tooltip = title
            
            self.tray_icon.setToolTip(tooltip)
        
        # Send notification
        if title and not self.player.same_metadata_as_previous:
            if artist:
                self.tray_icon.showMessage(
                    artist,  # Title
                    title,   # Body
                    QSystemTrayIcon.MessageIcon.Information,
                    5000  # 5 seconds
                )
            else:
                self.tray_icon.showMessage(
                    "Now Playing",
                    title,
                    QSystemTrayIcon.MessageIcon.Information,
                    5000
                )
    
    def _on_volume_changed(self, value):
        """
        Handle volume slider change.
        
        Args:
            value: Integer volume value (0-100)
        """
        value = max(0, min(100, int(value)))
        volume = value / 100.0
        if volume:
            self._unmuted_volume = volume
        self.player.set_volume(volume)
        
        # Save to config
        self.config['volume'] = volume
        self._save_config()
        
        self._sync_volume_controls()

    def _adjust_volume(self, step):
        self._on_volume_changed(round(self.config.get("volume", 1.0) * 100) + step)

    def _toggle_mute(self):
        value = round(self._unmuted_volume * 100) if self.config.get("volume", 1.0) == 0 else 0
        self._on_volume_changed(value)

    def _sync_volume_controls(self):
        value = round(self.config.get("volume", 1.0) * 100)
        self.volume_menu.setTitle(self._current_volume_text())
        self.volume_down_action.setEnabled(value > 0)
        self.volume_up_action.setEnabled(value < 100)
        self.mute_action.setChecked(value == 0)
        self.mute_action.setText("Unmute" if value == 0 else "Mute")
        # Temporarily allow no selection for values between the presets.
        self.volume_presets.setExclusive(False)
        for action in self.volume_presets.actions():
            action.setChecked(action.data() == value)
        self.volume_presets.setExclusive(True)
        self.now_playing.set_volume(value)

    def _refresh_now_playing(self):
        self.now_playing.set_track(self.current_station, self.current_metadata, self.playing)
        self.playback_action.setText("Stop playback" if self.playing else "Play")
        self.playback_action.setIcon(QIcon.fromTheme("media-playback-stop" if self.playing else "media-playback-start"))

    def _on_artwork_changed(self, pixmap, status):
        self.now_playing.set_artwork(pixmap, status)
        self.now_playing_action.setIcon(QIcon(pixmap) if not pixmap.isNull() else QIcon.fromTheme("audio-radio"))

    def _show_now_playing(self):
        # Let the compositor place a normal window; global tray coordinates are
        # not available on Wayland.
        self.now_playing.show()
        self.now_playing.activateWindow()

    def _show_about_dialog(self):
        """Show the About dialog with the bundled about.png image.
        Standard framed, fixed-size, centered on the primary screen. Click anywhere to close.
        Modal, but does not interfere with background playback/recording.
        """
        try:
            img_path = os.path.join(os.path.dirname(__file__), "../resources/about.png")
            pix = QPixmap(img_path)
            if pix.isNull():
                QMessageBox.information(None, "About traydio", "About image not found.")
                return

            # Scale down if wider than 50% of available screen width
            screen = QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                max_w = int(avail.width() * 0.5)
                if pix.width() > max_w:
                    pix = pix.scaledToWidth(max_w, Qt.TransformationMode.SmoothTransformation)

            dialog = QDialog()
            dialog.setWindowTitle("About traydio")
            dialog.setWindowModality(Qt.WindowModality.ApplicationModal)

            layout = QVBoxLayout(dialog)
            layout.setContentsMargins(0, 0, 0, 0)
            label = QLabel()
            label.setPixmap(pix)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(label)

            # Size to content and make fixed-size
            dialog.adjustSize()
            dialog.setFixedSize(dialog.sizeHint())

            # Click anywhere to close
            def close_on_click(_event):
                dialog.accept()

            dialog.mousePressEvent = close_on_click  # type: ignore[assignment]
            label.mousePressEvent = close_on_click   # type: ignore[assignment]

            # Center on primary screen
            if screen is not None:
                avail = screen.availableGeometry()
                center = avail.center()
                top_left = center - QPoint(dialog.width() // 2, dialog.height() // 2)
                dialog.move(top_left)

            dialog.exec()
        except Exception as exc:
            logger.error("Failed to show About dialog: %s", exc)
    
    def _on_record_action_toggled(self, checked: bool):
        """Handle record toggled via QAction (Wayland-friendly)."""
        if checked:
            recording_dir = self.config.get('recording_dir', os.path.expanduser('~/Music'))
            recording_format = self.config.get('recording_format', 'mp3')
            self.player.start_recording(recording_dir, recording_format)
            self.recording_started.emit(self.current_station)
        else:
            self.player.stop_recording()
            self.recording_stopped.emit(self.current_station)
    
    def _on_stream_error(self, error_type, error_msg, station_name):
        """
        Handle stream errors.
        
        Args:
            error_type: Type of error
            error_msg: Error message
            station_name: Name of the station that failed
        """
        logger.error(f"Stream error for {station_name}: {error_type} - {error_msg}")
        
        # Find the station data
        station_data = None
        for station in self.config.get('stations', []):
            if station['name'] == station_name:
                station_data = station
                break
        
        if station_data:
            # Try next URL for this station if available
            if 'current_url_index' not in station_data:
                station_data['current_url_index'] = 0
            
            if station_data['current_url_index'] < len(station_data['urls']) - 1:
                # Try next URL
                station_data['current_url_index'] += 1
                self.player.play_station(station_data)
                return
        
        # If we get here, all URLs for the current station failed
        # Try the next station in the list
        station_list = self.config.get('stations', [])
        if not station_list:
            self._stop_playback()
            self.tray_icon.showMessage(
                "Error",
                "No stations available",
                QSystemTrayIcon.MessageIcon.Critical,
                5000
            )
            return
        
        # Find the current station index
        current_idx = -1
        for i, station in enumerate(station_list):
            if station['name'] == station_name:
                current_idx = i
                break
        
        if current_idx >= 0:
            # Move to the next station or wrap around
            next_idx = (current_idx + 1) % len(station_list)
            next_station = station_list[next_idx]
            
            # Reset current URL index for failed station
            if station_data:
                station_data['current_url_index'] = 0
            
            # Play next station
            self._play_station(next_station['name'])
            
            # Show notification about station change
            self.tray_icon.showMessage(
                "Station Changed",
                f"Station {station_name} unavailable, switched to {next_station['name']}",
                QSystemTrayIcon.MessageIcon.Warning,
                5000
            )
        else:
            # Something went wrong, stop playback
            self._stop_playback()

    def _on_part_flushed(self, path: str, tags: dict):
        """Notify when a recording part or full track has been saved."""
        timeout = int(self.config.get('notify_info_timeout_ms', 5000))
        title = tags.get('artist') or "Recording Saved"
        body = tags.get('title') or os.path.basename(path)
        try:
            self.tray_icon.showMessage(
                title,
                body,
                QSystemTrayIcon.MessageIcon.Information,
                timeout
            )
        except Exception:
            pass

    def _on_cache_limit_warning(self, message: str):
        """Warn the user when WAV cache limit is approached and recording is auto-stopped."""
        timeout = int(self.config.get('notify_warning_timeout_ms', 8000))
        try:
            self.tray_icon.showMessage(
                "Recording Stopped",
                message,
                QSystemTrayIcon.MessageIcon.Warning,
                timeout
            )
        except Exception:
            pass
    
    def _update_station_checked_state(self):
        """Update the checked state of station menu items."""
        for action in self.station_actions:
            action.setChecked(action.text() == self.current_station)
    
    def _show_settings(self):
        """Show the settings dialog."""
        dialog = SettingsDialog(self.config)
        # Apply live while dialog stays open
        dialog.settings_applied.connect(self._apply_settings)
        if dialog.exec():
            # Apply final settings when user presses OK
            self._apply_settings(dialog.get_config())

    def _apply_settings(self, new_config: dict):
        """Apply settings to the running app and persist them. Silent, no dialogs."""
        old_buffer_settings = self.config.get('buffer_settings', {})

        # Clean legacy paused key if present
        new_config.pop("tray_icon_paused", None)

        # Persist
        self.config = new_config
        self._save_config()

        # Update tray icon immediately
        self.tray_icon.setIcon(self._get_tray_icon())

        # Update stations menu to reflect ordering/labels
        self._add_station_menu_items()

        # Update volume
        volume = self.config.get('volume', 1.0)
        self.player.set_volume(volume)
        if volume:
            self._unmuted_volume = volume
        self._sync_volume_controls()
        self.artwork.update(
            self.current_metadata, self.config.get("online_artwork", False)
        )

        # Update buffer settings on the player if changed
        new_buffer_settings = self.config.get('buffer_settings', {})
        if new_buffer_settings != old_buffer_settings:
            self.player.update_buffer_settings(new_buffer_settings)
    
    def _load_config(self) -> dict:
        """
        Load configuration from file.
        
        Returns:
            Dictionary with configuration
        """
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                # Migration: if old 'tray_icon_paused' exists and 'stopped' is empty, promote it.
                paused_val = config.get("tray_icon_paused", "")
                stopped_val = config.get("tray_icon_stopped", "")
                if paused_val and not stopped_val:
                    config["tray_icon_stopped"] = paused_val
                if "tray_icon_paused" in config:
                    config.pop("tray_icon_paused", None)
                return config
            except Exception as e:
                logger.error(f"Error loading config: {e}")
                return DEFAULT_CONFIG.copy()
        return DEFAULT_CONFIG.copy()
    
    def _save_config(self):
        """Save configuration to file."""
        try:
            with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
                json.dump(self.config, f, indent=2)
            try:
                os.chmod(CONFIG_FILE, 0o600)
            except OSError as exc:
                logger.warning("Unable to enforce permissions on config file: %s", exc)
        except Exception as e:
            logger.error(f"Error saving config: {e}")
    
    def _quit(self):
        """Quit the application."""
        # Save current state
        self.config['playing_on_startup'] = self.playing
        self._save_config()
        
        # Stop playback and recording
        self.artwork.clear()
        self.player.stop()
        
        # Quit application
        QApplication.quit()
    
    def show(self):
        """Show the tray icon."""
        self.tray_icon.show()
    