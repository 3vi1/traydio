"""Browse the live Radio Browser station directory."""

import json
import logging
from urllib.parse import urlencode

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)

logger = logging.getLogger(__name__)
API_URL = "https://de1.api.radio-browser.info/json"
PAGE_SIZE = 100
RESPONSE_LIMIT = 1024 * 1024
UNKNOWN_GENRE = "<Unknown>"

# Radio Browser tags mix genres with locations, formats and other descriptors.
GENRE_TAGS = {
    "Alternative": ("alternative rock",),
    "Blues": (),
    "Christian": ("christian music", "gospel"),
    "Classical": ("classical music", "orchestral", "opera", "baroque"),
    "Country": ("country music", "bluegrass"),
    "Dance": ("dance music", "edm", "club dance electronic house trance"),
    "Disco": (),
    "Easy Listening": ("lounge",),
    "Electronic": ("electronica", "house", "techno", "trance", "ambient", "drum and bass"),
    "Folk": ("folk music",),
    "Funk": (),
    "Hip Hop": ("hip-hop", "hiphop", "rap"),
    "Indie": ("indie pop", "indie rock"),
    "Jazz": ("smooth jazz", "big band", "swing"),
    "Latin": ("latin music", "salsa", "bachata", "reggaeton"),
    "Metal": ("heavy metal",),
    "News": ("information",),
    "Oldies": ("classic hits",),
    "Pop": ("pop music", "top 40", "top40"),
    "R&B": ("rnb", "rhythm and blues"),
    "Reggae": ("ska", "dub"),
    "Rock": ("classic rock", "hard rock", "punk rock"),
    "Soul": (),
    "Talk": ("talk radio",),
    "World": ("world music",),
}
GENRE_BY_TAG = {
    tag: genre for genre, aliases in GENRE_TAGS.items() for tag in (genre.casefold(), *aliases)
}


def _station_genres(tags):
    if not isinstance(tags, str):
        return set()
    normalized = (" ".join(tag.casefold().split()) for tag in tags.split(","))
    return {GENRE_BY_TAG[tag] for tag in normalized if tag in GENRE_BY_TAG}


def _stations_from_rows(rows):
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name, country, region = row.get("name"), row.get("country"), row.get("state")
        if not isinstance(name, str) or not name.strip():
            continue
        for field in ("url_resolved", "url"):
            raw_url = row.get(field)
            if not isinstance(raw_url, str) or any(c.isspace() for c in raw_url):
                continue
            url = QUrl(raw_url, QUrl.ParsingMode.StrictMode)
            if not url.isValid() or url.scheme() not in ("https", "http") or not url.host() or url.userInfo():
                continue
            stream = url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
            if stream not in seen:
                seen.add(stream)
                yield (
                    " ".join(name.split()),
                    stream,
                    " ".join(country.split()) if isinstance(country, str) else "",
                    " ".join(region.split()) if isinstance(region, str) else "",
                    _station_genres(row.get("tags")),
                )
            break


class _DirectoryItem(QTreeWidgetItem):
    def __lt__(self, other):
        def sort_key(item):
            label = item.text(0)
            is_station = item.data(0, Qt.ItemDataRole.UserRole) is not None
            return is_station, not is_station and item.parent() is None and label == UNKNOWN_GENRE, label.casefold()

        return sort_key(self) < sort_key(other)


class StationBrowserDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Browse Online Stations")
        self.resize(540, 420)
        self.network = QNetworkAccessManager(self)
        self._replies = {}
        self._streams = set()
        self._groups = {}
        self._filters = {}
        self._offset = 0
        self.selection = None

        layout = QVBoxLayout(self)
        search_row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setAccessibleName("Station name")
        self.query.setPlaceholderText("Search by station name, or leave blank for popular stations")
        self.query.setMaxLength(120)
        self.query.returnPressed.connect(self.search)
        search_row.addWidget(self.query)
        button = QPushButton("Search")
        button.setAutoDefault(False)
        button.clicked.connect(self.search)
        search_row.addWidget(button)
        layout.addLayout(search_row)

        genre_row = QHBoxLayout()
        self.genre = QComboBox()
        self.genre.setEditable(True)
        self.genre.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.genre.setAccessibleName("Genre or tag")
        self.genre.addItem("All genres")
        self.genre.setToolTip("Pick a Radio Browser tag or type one, then press Search.")
        genre_row.addWidget(QLabel("Genre or tag:"))
        genre_row.addWidget(self.genre, 1)
        layout.addLayout(genre_row)

        self.results = QTreeWidget()
        self.results.setHeaderLabel("Genres and stations")
        self.results.setAccessibleName("Online station results")
        self.results.setUniformRowHeights(True)
        self.results.itemActivated.connect(self.accept)
        layout.addWidget(self.results)
        self.status = QLabel("Station listings provided by Radio Browser.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.load_more = QPushButton("Load More")
        self.load_more.setAutoDefault(False)
        self.load_more.setEnabled(False)
        self.load_more.clicked.connect(self._load_page)
        layout.addWidget(self.load_more)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.use_station = buttons.addButton("Use Station", QDialogButtonBox.ButtonRole.AcceptRole)
        self.use_station.setAutoDefault(False)
        self.use_station.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.results.currentItemChanged.connect(
            lambda current, previous: self.use_station.setEnabled(self._station_data(current) is not None)
        )
        layout.addWidget(buttons)
        self.finished.connect(self._cancel_requests)

    def _cancel_requests(self):
        for path in tuple(self._replies):
            self._cancel_request(path)

    def _cancel_request(self, path):
        reply = self._replies.pop(path, None)
        if reply is not None:
            reply.abort()

    def load_genres(self):
        def loaded(rows):
            tags = {
                row["name"] for row in rows if isinstance(row, dict)
                and isinstance(row.get("name"), str) and row["name"].strip()
            }
            self.genre.addItems(sorted(tags, key=str.casefold))

        def failed():
            self.genre.setToolTip("Tag suggestions unavailable. You can still type a tag and press Search.")

        self._request("tags", dict(hidebroken="true", order="stationcount", reverse="true", limit=100),
                      loaded, failed)

    def search(self):
        self.results.clear()
        self._streams.clear()
        self._groups.clear()
        self._offset = 0
        self._filters = {}
        name = self.query.text().strip()
        if name:
            self._filters["name"] = name
        tag = self.genre.currentText().strip()
        if tag and tag != self.genre.itemText(0):
            self._filters.update(tag=tag, tagExact="true")
        self._load_page()

    def _load_page(self):
        self.load_more.setEnabled(False)
        self.status.setText("Loading stations from Radio Browser...")
        params = dict(hidebroken="true", order="votes", reverse="true", limit=PAGE_SIZE,
                      offset=self._offset, **self._filters)
        self._request("stations/search", params, self._show_page, self._search_failed)

    def _group(self, key, label, parent):
        if key not in self._groups:
            self._groups[key] = _DirectoryItem(parent, [label])
        return self._groups[key]

    def _show_page(self, rows):
        for name, stream, country, region, genres in _stations_from_rows(rows):
            if stream in self._streams:
                continue
            self._streams.add(stream)
            if genres:
                parents = [self._group((genre,), genre, self.results) for genre in genres]
            else:
                unknown = self._group((UNKNOWN_GENRE,), UNKNOWN_GENRE, self.results)
                country_key = (UNKNOWN_GENRE, country.casefold())
                parent = self._group(country_key, country or "Unknown country", unknown)
                if region:
                    parent = self._group(country_key + (region.casefold(),), region, parent)
                parents = [parent]
            for parent in parents:
                item = _DirectoryItem(parent, [name])
                item.setData(0, Qt.ItemDataRole.UserRole, (name, stream))
        self.results.sortItems(0, Qt.SortOrder.AscendingOrder)
        self._offset += len(rows)
        has_more = len(rows) >= PAGE_SIZE
        self.load_more.setEnabled(has_more)
        if self._streams:
            suffix = "" if has_more else " No more results."
            self.status.setText(f"{len(self._streams)} stations loaded from Radio Browser.{suffix}")
        elif has_more:
            self.status.setText("No usable stations on this page. Choose Load More to continue.")
        else:
            self.status.setText("No stations found. Try a different name or tag.")

    def _request(self, path, params, loaded, failed):
        self._cancel_request(path)
        request = QNetworkRequest(QUrl(f"{API_URL}/{path}?{urlencode(params)}"))
        request.setRawHeader(b"User-Agent", b"Traydio/1.0")
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.SameOriginRedirectPolicy,
        )
        reply = self.network.get(request)
        self._replies[path] = reply
        reply.setReadBufferSize(RESPONSE_LIMIT + 1)
        timeout = QTimer(reply)
        timeout.setSingleShot(True)
        timeout.timeout.connect(reply.abort)
        timeout.start(10000)

        def fail(reason):
            logger.warning("Radio Browser %s request failed: %s", path, reason)
            failed()

        def finish():
            timeout.stop()
            try:
                if self._replies.get(path) is not reply:
                    return
                del self._replies[path]
                if reply.bytesAvailable() > RESPONSE_LIMIT:
                    fail("Response too large")
                elif reply.error() != QNetworkReply.NetworkError.NoError:
                    fail(reply.errorString())
                else:
                    try:
                        rows = json.loads(bytes(reply.readAll()))
                        if not isinstance(rows, list):
                            raise ValueError("Expected a list")
                    except (ValueError, RecursionError) as exc:
                        fail(str(exc))
                        return
                    loaded(rows)
            finally:
                reply.deleteLater()

        reply.finished.connect(finish)
        reply.readyRead.connect(lambda: reply.abort() if reply.bytesAvailable() > RESPONSE_LIMIT else None)

    def _search_failed(self):
        if self._offset:
            self.load_more.setEnabled(True)
            self.status.setText("Couldn't load more stations. Choose Load More to retry.")
        else:
            self.status.setText("Couldn't load stations. Try again, or cancel to enter a station manually.")

    @staticmethod
    def _station_data(item):
        return item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None

    def accept(self):
        station = self._station_data(self.results.currentItem())
        if station is not None:
            self.selection = station
            super().accept()
