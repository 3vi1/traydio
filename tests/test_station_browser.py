import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from PyQt6.QtCore import QByteArray, QObject, Qt, pyqtSignal
from PyQt6.QtNetwork import QNetworkReply
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog

from traydio.settings import StationDialog
from traydio.station_browser import PAGE_SIZE, StationBrowserDialog, _stations_from_rows

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


class DirectoryReply(QObject):
    finished = pyqtSignal()
    readyRead = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.abort = Mock()
        self.setReadBufferSize = Mock()
        self.error = Mock(return_value=QNetworkReply.NetworkError.NoError)
        self.errorString = Mock(return_value="Test connection failure")
        self.data = b""

    def bytesAvailable(self):
        return len(self.data)

    def readAll(self):
        return QByteArray(self.data)

    def complete(self, data):
        self.data = data
        self.finished.emit()


class StationBrowserTests(unittest.TestCase):
    def test_popular_stations_and_search_results_sort_genres_with_a_regional_fallback(self):
        dialog = StationBrowserDialog()
        self.addCleanup(dialog.deleteLater)
        dialog.network = Mock()
        data = json.dumps([
            {"name": "Zulu FM", "url": "https://example.test/zulu", "country": "USA", "state": "Texas",
             "tags": "rock, Smooth   JAZZ , jazz, USA"},
            {"name": "alpha FM", "url": "https://example.test/alpha", "tags": "Jazz"},
            {"name": "Beta FM", "url": "https://example.test/beta", "country": "USA", "state": "Arizona",
             "tags": "Arizona,English,music,rock county"},
            {"name": "Direct FM", "url": "https://example.test/direct", "country": "USA", "state": None},
            {"name": "Region FM", "url": "https://example.test/region", "country": "Canada", "state": "Arizona"},
            {"name": "Unknown FM", "url": "https://example.test/unknown", "tags": ["jazz"]},
        ]).encode()

        for query in ("", "FM"):
            with self.subTest(query=query):
                reply = DirectoryReply()
                dialog.network.get.return_value = reply
                dialog.query.setText(query)
                dialog.search()
                reply.complete(data)
                root = dialog.results.invisibleRootItem()
                self.assertEqual(self.child_labels(root), ["Jazz", "Rock", "<Unknown>"])
                self.assertEqual(self.child_labels(root.child(0)), ["alpha FM", "Zulu FM"])
                self.assertEqual(self.child_labels(root.child(1)), ["Zulu FM"])
                unknown = root.child(2)
                self.assertEqual(self.child_labels(unknown), ["Canada", "Unknown country", "USA"])
                self.assertEqual(self.child_labels(unknown.child(0).child(0)), ["Region FM"])
                self.assertEqual(self.child_labels(unknown.child(1)), ["Unknown FM"])
                usa = unknown.child(2)
                self.assertEqual(self.child_labels(usa), ["Arizona", "Direct FM"])
                self.assertEqual(self.child_labels(usa.child(0)), ["Beta FM"])
                self.assertIn("6 stations loaded", dialog.status.text())

    @staticmethod
    def child_labels(item):
        return [item.child(i).text(0) for i in range(item.childCount())]

    def test_prefers_resolved_streams_filters_invalid_urls_and_removes_duplicates(self):
        data = [
            {"name": " Jazz FM ", "url": "http://example.test/playlist",
             "url_resolved": "https://example.test/stream?quality=high", "country": "UK"},
            {"name": "Duplicate", "url": "https://example.test/stream?quality=high"},
            {"name": "Fallback", "url_resolved": "file:///example", "url": "http://example.test/live"},
            {"name": "Bad URL", "url": "https://example.test/a\nhttps://example.test/b"},
            {"name": "Credentials", "url": "https://user:pass@example.test/live"},
            {"name": "Missing host", "url": "https:///live"},
        ]
        self.assertEqual(list(_stations_from_rows(data)), [
            ("Jazz FM", "https://example.test/stream?quality=high", "UK", "", set()),
            ("Fallback", "http://example.test/live", "", "", set()),
        ])

    def test_load_more_preserves_expanded_group_and_selection_while_sorting_new_stations(self):
        dialog = StationBrowserDialog()
        self.addCleanup(dialog.deleteLater)
        first, failed, second = DirectoryReply(), DirectoryReply(), DirectoryReply()
        dialog.network = Mock()
        dialog.network.get.side_effect = [first, failed, second]
        dialog.search()
        first.complete(json.dumps([
            {"name": f"Zulu {n:03}", "url": f"https://example.test/{n}", "tags": "jazz"}
            for n in range(PAGE_SIZE)
        ]).encode())
        group = dialog.results.topLevelItem(0)
        self.assertEqual(group.childCount(), PAGE_SIZE)
        group.setExpanded(True)
        selected = group.child(0)
        dialog.results.setCurrentItem(selected)
        dialog.load_more.click()
        failed.error.return_value = QNetworkReply.NetworkError.TimeoutError
        with self.assertLogs("traydio.station_browser", level="WARNING"):
            failed.complete(b"")
        self.assertEqual(group.childCount(), PAGE_SIZE)
        dialog.load_more.click()
        for request in dialog.network.get.call_args_list[1:]:
            self.assertEqual(parse_qs(request.args[0].url().query())["offset"], [str(PAGE_SIZE)])
        second.complete(b'[{"name":"alpha","url":"https://example.test/new","tags":"Smooth Jazz,Blues"},'
                        b'{"name":"Duplicate","url":"https://example.test/0","tags":"jazz"}]')
        self.assertEqual(self.child_labels(dialog.results.invisibleRootItem()), ["Blues", "Jazz"])
        self.assertEqual(group.childCount(), PAGE_SIZE + 1)
        self.assertTrue(group.isExpanded())
        self.assertEqual(group.child(0).text(0), "alpha")
        self.assertIs(dialog.results.currentItem(), selected)
        self.assertFalse(dialog.load_more.isEnabled())

    def test_genre_suggestions_and_custom_tag_filter_with_name(self):
        dialog = StationBrowserDialog()
        self.addCleanup(dialog.deleteLater)
        tags, page = DirectoryReply(), DirectoryReply()
        dialog.network = Mock()
        dialog.network.get.side_effect = [tags, page]
        dialog.load_genres()
        self.assertTrue(dialog.network.get.call_args.args[0].url().path().endswith("/tags"))
        tags.complete(b'[{"name":"rock"},{"name":"jazz"},{"name":"rock"}]')
        self.assertEqual([dialog.genre.itemText(i) for i in range(dialog.genre.count())],
                         ["All genres", "jazz", "rock"])
        dialog.genre.setEditText("soul & funk")
        dialog.query.setText("Live FM")
        dialog.search()
        params = parse_qs(dialog.network.get.call_args.args[0].url().query())
        self.assertEqual(params["tag"], ["soul & funk"])
        self.assertEqual(params["tagExact"], ["true"])
        self.assertEqual(params["name"], ["Live FM"])
        self.assertEqual(params["offset"], ["0"])
        dialog.reject()
        page.abort.assert_called_once()

    def test_search_can_be_replaced_and_result_selected_with_keyboard(self):
        dialog = StationBrowserDialog()
        self.addCleanup(dialog.deleteLater)
        old, current = DirectoryReply(), DirectoryReply()
        dialog.network = Mock()
        dialog.network.get.side_effect = [old, current]
        dialog.search()
        self.assertNotIn("name", dialog.network.get.call_args.args[0].url().query())
        dialog.show()
        dialog.query.setText("Jazz + Radio & More")
        QTest.keyClick(dialog.query, Qt.Key.Key_Return)
        old.abort.assert_called_once()
        url = dialog.network.get.call_args.args[0].url().toString()
        self.assertEqual(parse_qs(urlsplit(url).query)["name"], ["Jazz + Radio & More"])
        current.complete(b'[{"name":"Jazz FM","url_resolved":"https://example.test/jazz",'
                         b'"country":"USA","state":"Texas"}]')
        old.complete(b"[]")
        self.assertEqual(dialog.results.topLevelItemCount(), 1)
        unknown = dialog.results.topLevelItem(0)
        country = unknown.child(0)
        region = country.child(0)
        unknown.setExpanded(True)
        country.setExpanded(True)
        for branch in (unknown, country, region):
            dialog.results.setCurrentItem(branch)
            self.assertFalse(dialog.use_station.isEnabled())
            QTest.keyClick(dialog.results, Qt.Key.Key_Return)
            self.assertIsNone(dialog.selection)
            self.assertTrue(dialog.isVisible())
        region.setExpanded(True)
        dialog.results.setCurrentItem(region.child(0))
        self.assertTrue(dialog.use_station.isEnabled())
        QTest.keyClick(dialog.results, Qt.Key.Key_Return)
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.selection, ("Jazz FM", "https://example.test/jazz"))

    def test_failure_empty_results_and_cancel_leave_no_selectable_station(self):
        dialog = StationBrowserDialog()
        self.addCleanup(dialog.deleteLater)
        failed, empty, pending = DirectoryReply(), DirectoryReply(), DirectoryReply()
        dialog.network = Mock()
        dialog.network.get.side_effect = [failed, empty, pending]
        dialog.search()
        failed.error.return_value = QNetworkReply.NetworkError.ConnectionRefusedError
        with self.assertLogs("traydio.station_browser", level="WARNING"):
            failed.complete(b"")
        self.assertIn("enter a station manually", dialog.status.text())
        dialog.search()
        empty.complete(b"[]")
        self.assertIn("No stations found", dialog.status.text())
        self.assertFalse(dialog.use_station.isEnabled())
        dialog.search()
        dialog.reject()
        pending.abort.assert_called_once()
        self.assertIsNone(dialog.selection)

    def test_browse_cancel_keeps_manual_input_and_selection_fills_editable_form(self):
        form = StationDialog()
        self.addCleanup(form.deleteLater)
        form.name_edit.setText("Custom")
        form.urls_edit.setPlainText("rtsp://example.test/custom")
        with patch("traydio.settings.StationBrowserDialog") as browser:
            browser.return_value.exec.return_value = QDialog.DialogCode.Rejected
            form._browse_online()
            self.assertEqual(form.get_station_data()["name"], "Custom")
            self.assertEqual(form.get_station_data()["urls"], ["rtsp://example.test/custom"])
            browser.return_value.exec.return_value = QDialog.DialogCode.Accepted
            browser.return_value.selection = ("Jazz FM", "https://example.test/jazz")
            form._browse_online()
        self.assertEqual(form.get_station_data()["urls"], ["https://example.test/jazz"])
        form.name_edit.setText("My Jazz Station")
        form.urls_edit.append("https://example.test/backup")
        form.accept()
        self.assertEqual(form.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(form.get_station_data(), {
            "name": "My Jazz Station", "urls": ["https://example.test/jazz", "https://example.test/backup"],
            "current_url_index": 0,
        })
