import copy
import json
import unittest
from unittest.mock import Mock, patch

from PyQt6.QtCore import QByteArray, QBuffer, QIODevice, QObject, QUrl, QUrlQuery, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtNetwork import QNetworkReply
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication

from traydio.app import TraydioApp
from traydio.artwork import ArtworkLoader, MAX_ARTWORK_BYTES
from traydio.audio import Gst, StreamPlayer
from traydio.config import DEFAULT_CONFIG
from traydio.settings import SettingsDialog

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


def image_bytes(width=20, height=20):
    pixmap = QPixmap(width, height)
    pixmap.fill()
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    pixmap.save(buffer, "PNG")
    return bytes(data)


class FakeReply(QObject):
    readyRead = pyqtSignal()
    finished = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.data = b""
        self.aborted = False

    def read(self, size):
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk

    def bytesAvailable(self):
        return len(self.data)

    def abort(self):
        self.aborted = True

    def error(self):
        return QNetworkReply.NetworkError.OperationCanceledError if self.aborted else QNetworkReply.NetworkError.NoError

    def errorString(self):
        return "Cancelled"

    def complete(self, data):
        self.data = data
        self.readyRead.emit()
        self.finished.emit()


class ArtworkTests(unittest.TestCase):
    def setUp(self):
        self.loader = ArtworkLoader()
        self.network = Mock()
        self.loader.network = self.network
        self.spy = QSignalSpy(self.loader.changed)

    def tearDown(self):
        self.loader.clear()
        self.loader.deleteLater()

    def test_embedded_art_never_contacts_network_even_when_online(self):
        self.loader.update({"artist": "Artist", "title": "Title", "image": image_bytes()}, online=True)
        self.network.get.assert_not_called()
        self.assertFalse(self.spy[-1][0].isNull())
        self.assertEqual(self.spy[-1][1], "Stream artwork")

    def test_lookup_requires_consent_and_artist_and_title(self):
        self.loader.update({"artist": "Artist", "title": "Title"})
        self.loader.update({"title": "Title"}, online=True)
        self.network.get.assert_not_called()

    def test_combined_icy_title_is_used_for_artwork_search(self):
        self.network.get.return_value = FakeReply()
        self.loader.update({"title": "Artist - Song - Live"}, online=True)
        url = self.network.get.call_args.args[0].url()
        self.assertEqual(QUrlQuery(url).queryItemValue("term"), "Artist Song - Live")

    def test_search_download_cache_and_duplicate_metadata(self):
        search, image = FakeReply(), FakeReply()
        self.network.get.side_effect = [search, image]
        metadata = {"artist": "Artist", "title": "Title"}
        self.loader.update(metadata, online=True)
        self.loader.update(metadata, online=True)
        self.assertEqual(self.network.get.call_count, 1)
        request = self.network.get.call_args.args[0]
        self.assertEqual(request.url().host(), "itunes.apple.com")
        search.complete(json.dumps({"results": [{
            "artistName": "Artist", "trackName": "Title",
            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/100x100bb.jpg",
        }]}).encode())
        self.assertEqual(self.network.get.call_count, 2)
        image.complete(image_bytes())
        self.assertEqual(self.spy[-1][1], "Artwork from iTunes")
        self.loader.clear()
        self.loader.update(metadata, online=True)
        self.assertEqual(self.network.get.call_count, 2)
        self.assertFalse(self.spy[-1][0].isNull())

    def test_stale_reply_cannot_replace_new_track_or_stopped_art(self):
        old = FakeReply()
        self.network.get.return_value = old
        callback = Mock()
        self.loader._get(QUrl("https://example.test/"), self.loader._generation, callback)
        self.loader.clear()
        self.assertTrue(old.aborted)
        old.complete(b"old")
        callback.assert_not_called()
        self.loader.update({"image": image_bytes()})
        self.assertEqual(self.spy[-1][1], "Stream artwork")

    def test_disabling_online_lookup_cancels_pending_request(self):
        reply = FakeReply()
        self.network.get.return_value = reply
        metadata = {"artist": "Artist", "title": "Title"}
        self.loader.update(metadata, online=True)
        self.loader.update(metadata, online=False)
        self.assertTrue(reply.aborted)
        reply.complete(b'{"results":[]}')
        self.assertEqual(self.spy[-1][1], "No artwork")
        self.assertEqual(self.network.get.call_count, 1)

    def test_failed_or_oversized_downloads_are_reported(self):
        for data in (b"{}", b"x" * (MAX_ARTWORK_BYTES + 1)):
            reply = FakeReply()
            self.network.get.return_value = reply
            with self.assertLogs("traydio.artwork", level="WARNING"):
                self.loader.update({"artist": "Artist", "title": str(len(data))}, online=True)
                reply.complete(data)
            self.assertEqual(self.spy[-1][1], "Artwork unavailable")

    def test_no_match_does_not_download_unrelated_art(self):
        reply = FakeReply()
        self.network.get.return_value = reply
        self.loader.update({"artist": "Artist", "title": "Title"}, online=True)
        reply.complete(json.dumps({"results": [{
            "artistName": "Someone else", "trackName": "Title",
            "artworkUrl100": "https://is1-ssl.mzstatic.com/cover.jpg",
        }]}).encode())
        self.assertEqual(self.network.get.call_count, 1)
        self.assertEqual(self.spy[-1][1], "No matching artwork")

    def test_network_failure_and_invalid_cover_leave_explicit_status(self):
        reply = FakeReply()
        self.network.get.return_value = reply
        self.loader.update({"artist": "Artist", "title": "Title"}, online=True)
        reply.abort()
        with patch.object(reply, "read", return_value=None) as read:
            with self.assertLogs("traydio.artwork", level="WARNING") as logs:
                reply.finished.emit()
            read.assert_not_called()
        self.assertIn("Cancelled", logs.output[0])
        self.assertEqual(self.spy[-1][1], "Artwork unavailable")
        with self.assertLogs("traydio.artwork", level="WARNING"):
            self.loader._image_finished(b"not an image", ("Artist", "Title"))
        self.assertTrue(self.spy[-1][0].isNull())
        self.assertEqual(self.spy[-1][1], "Artwork unavailable")

    def test_unreadable_reply_body_is_reported_instead_of_parsed(self):
        for signal in ("readyRead", "finished"):
            with self.subTest(signal=signal):
                reply = FakeReply()
                reply.data = b"unreadable"
                self.network.get.return_value = reply
                self.loader.update({"artist": "Artist", "title": signal}, online=True)
                with patch.object(reply, "read", return_value=None):
                    with self.assertLogs("traydio.artwork", level="WARNING") as logs:
                        getattr(reply, signal).emit()
                        if signal == "readyRead":
                            self.assertTrue(reply.aborted)
                            reply.finished.emit()
                self.assertIn("unable to read response", logs.output[0])
                self.assertTrue(self.spy[-1][0].isNull())
                self.assertEqual(self.spy[-1][1], "Artwork unavailable")

    def test_image_dimensions_and_cache_memory_are_bounded(self):
        self.assertLessEqual(self.loader._decode(image_bytes(800, 600)).width(), 448)
        with self.assertLogs("traydio.artwork", level="WARNING"):
            self.assertTrue(self.loader._decode(image_bytes(4097, 1)).isNull())
        for n in range(40):
            self.loader._remember(("Artist", str(n)), QPixmap())
        self.assertEqual(len(self.loader._cache), 32)


class PlayerUiTests(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(DEFAULT_CONFIG)
        patches = [
            patch("traydio.app.ensure_config"),
            patch.object(TraydioApp, "_configure_logging"),
            patch.object(TraydioApp, "_load_config", return_value=self.config),
            patch.object(TraydioApp, "_save_config"),
            patch("traydio.app.StreamPlayer"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.app = TraydioApp()
        self.app.tray_icon.showMessage = Mock()

    def tearDown(self):
        self.app.artwork.clear()
        self.app.now_playing.close()
        self.app.now_playing.deleteLater()
        self.app.tray_menu.deleteLater()
        self.app.tray_icon.deleteLater()
        self.app.deleteLater()
        APP.processEvents()

    def test_menu_volume_steps_bounds_presets_and_slider_stay_synced(self):
        self.app.volume_down_action.trigger()
        self.assertEqual(self.config["volume"], 0.75)
        self.assertTrue(self.app.volume_presets.actions()[3].isChecked())
        self.assertEqual(self.app.now_playing.slider.value(), 75)
        self.app.now_playing.slider.setValue(73)
        self.assertEqual(self.config["volume"], 0.73)
        self.assertFalse(any(a.isChecked() for a in self.app.volume_presets.actions()))
        for _ in range(30):
            self.app.volume_up_action.trigger()
        self.assertEqual(self.config["volume"], 1.0)
        self.assertFalse(self.app.volume_up_action.isEnabled())
        self.app.volume_presets.actions()[0].trigger()
        self.assertEqual(self.config["volume"], 0)
        self.assertFalse(self.app.volume_down_action.isEnabled())
        self.assertEqual(self.app.now_playing.volume_label.text(), "0%")
        self.app.player.set_volume.assert_called_with(0.0)

    def test_mute_restores_previous_volume_and_settings_sync_every_control(self):
        self.app.mute_action.trigger()
        self.assertEqual(self.config["volume"], 0)
        self.app.now_playing.mute_button.click()
        self.assertEqual(self.config["volume"], 0.8)
        updated = {**self.config, "volume": 0.25}
        self.app._apply_settings(updated)
        self.assertEqual(self.app.now_playing.slider.value(), 25)
        self.assertEqual(self.app.volume_menu.title(), "Volume: 25%")
        self.app.mute_action.trigger()
        self.app.mute_action.trigger()
        self.assertEqual(self.app.config["volume"], 0.25)

    def test_metadata_station_changes_and_stop_clear_old_art(self):
        self.app._play_station("Lush")
        metadata = {"title": "<b>Track</b>", "artist": "Artist", "image": image_bytes()}
        self.app._on_metadata_changed(metadata)
        self.assertEqual(self.app.now_playing.title.text(), "<b>Track</b>")
        self.assertEqual(self.app.now_playing.artwork_status.text(), "Stream artwork")
        self.assertEqual(self.app.playback_action.text(), "Stop playback")
        self.app._play_station("Secret Agent")
        self.assertEqual(self.app.now_playing.title.text(), "Live radio")
        self.assertEqual(self.app.now_playing.artwork_status.text(), "No artwork")
        self.app._on_metadata_changed(metadata)
        self.app._stop_playback()
        self.app._on_metadata_changed(metadata)
        self.assertEqual(self.app.now_playing.title.text(), "Not playing")
        self.assertEqual(self.app.now_playing.artwork_status.text(), "No artwork")

    def test_panel_is_modeless_reusable_and_does_not_change_tray_toggle(self):
        self.app.now_playing_action.trigger()
        self.assertTrue(self.app.now_playing.isVisible())
        self.assertFalse(self.app.now_playing.isModal())
        self.app.now_playing.close()
        self.app.now_playing_action.trigger()
        self.assertTrue(self.app.now_playing.isVisible())
        self.app.now_playing.play_button.click()
        self.assertTrue(self.app.playing)
        self.app.playback_action.trigger()
        self.assertFalse(self.app.playing)

    def test_artwork_setting_is_opt_in_and_apply_tracks_changes(self):
        settings = SettingsDialog(self.config)
        self.assertFalse(settings.online_artwork_check.isChecked())
        settings.online_artwork_check.setChecked(True)
        self.assertTrue(settings.apply_button.isEnabled())
        self.assertTrue(settings.get_config()["online_artwork"])
        settings.deleteLater()


class StreamArtworkTests(unittest.TestCase):
    def test_partial_tags_merge_but_new_title_discards_previous_art(self):
        player = StreamPlayer.__new__(StreamPlayer)
        player.signals = StreamPlayer.Signals()
        player.metadata_changed = player.signals.metadata_changed
        player.current_metadata = {}
        player.previous_metadata = {}
        player.is_recording = True
        player._rotate_recording_file = Mock()
        spy = QSignalSpy(player.metadata_changed)

        def send(tags):
            message = Gst.Message.new_tag(None, tags)
            player._on_bus_message(None, message)

        tags = Gst.TagList.new_empty()
        tags.add_value(Gst.TagMergeMode.REPLACE, "title", "First")
        tags.add_value(Gst.TagMergeMode.REPLACE, "artist", "Artist")
        send(tags)
        tags = Gst.TagList.new_empty()
        data = image_bytes()
        buffer = Gst.Buffer.new_wrapped(data)
        sample = Gst.Sample.new(buffer, Gst.Caps.from_string("image/png"), None, None)
        tags.add_value(Gst.TagMergeMode.REPLACE, "image", sample)
        send(tags)
        self.assertEqual(spy[-1][0]["title"], "First")
        self.assertEqual(spy[-1][0]["image"], data)
        self.assertEqual(player._rotate_recording_file.call_count, 1)
        tags = Gst.TagList.new_empty()
        tags.add_value(Gst.TagMergeMode.REPLACE, "title", "Second")
        send(tags)
        self.assertEqual(spy[-1][0], {"title": "Second"})
        self.assertEqual(player._rotate_recording_file.call_count, 2)


if __name__ == "__main__":
    unittest.main()
