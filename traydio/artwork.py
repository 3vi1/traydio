"""Bounded, asynchronous artwork loading using Qt's network event loop."""

import json
import logging
import unicodedata
from collections import OrderedDict

from PyQt6.QtCore import QByteArray, QBuffer, QIODevice, QObject, Qt, QUrl, QUrlQuery, pyqtSignal
from PyQt6.QtGui import QImageReader, QPixmap
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

logger = logging.getLogger(__name__)
MAX_ARTWORK_BYTES = 2 * 1024 * 1024


def _normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


class ArtworkLoader(QObject):
    changed = pyqtSignal(QPixmap, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.network = QNetworkAccessManager(self)
        self._generation = 0
        self._replies = set()
        self._key = None
        self._cache = OrderedDict()

    def clear(self):
        self._generation += 1
        self._key = None
        for reply in tuple(self._replies):
            reply.abort()
        self.changed.emit(QPixmap(), "No artwork")

    def update(self, metadata, online=False):
        image = metadata.get("image", b"")
        artist = metadata.get("artist", "").strip()
        title = metadata.get("title", "").strip()
        if not artist and " - " in title:
            artist, title = (part.strip() for part in title.split(" - ", 1))
        key = (artist, title, image, online)
        if key == self._key:
            return
        self.clear()
        self._key = key
        generation = self._generation
        if image:
            pixmap = self._decode(image)
            if not pixmap.isNull():
                self.changed.emit(pixmap, "Stream artwork")
                return
        if not online or not artist or not title:
            return
        track = (artist, title)
        if track in self._cache:
            self._cache.move_to_end(track)
            pixmap = self._cache[track]
            self.changed.emit(pixmap, "Artwork from iTunes" if not pixmap.isNull() else "No matching artwork")
            return
        self.changed.emit(QPixmap(), "Looking up artwork...")
        url = QUrl("https://itunes.apple.com/search")
        query = QUrlQuery()
        query.addQueryItem("term", f"{artist} {title}")
        query.addQueryItem("entity", "song")
        query.addQueryItem("limit", "5")
        url.setQuery(query)
        self._get(url, generation, lambda data: self._search_finished(data, track, generation))

    def _get(self, url, generation, callback):
        request = QNetworkRequest(url)
        request.setTransferTimeout(8000)
        request.setMaximumRedirectsAllowed(3)
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy,
        )
        request.setRawHeader(b"User-Agent", b"Traydio/1.0")
        reply = self.network.get(request)
        self._replies.add(reply)
        data = bytearray()
        read_error = None

        def read():
            if not reply.bytesAvailable():
                return None
            chunk = reply.read(MAX_ARTWORK_BYTES + 1 - len(data))
            if chunk is None:
                return "unable to read response"
            data.extend(chunk)
            if len(data) > MAX_ARTWORK_BYTES:
                return "response too large"
            return None

        def ready_read():
            nonlocal read_error
            if read_error is not None or generation != self._generation:
                return
            read_error = read()
            if read_error is not None:
                reply.abort()

        def finished():
            self._replies.discard(reply)
            try:
                if generation != self._generation:
                    return
                failure = read_error
                if failure is None:
                    if reply.error() != QNetworkReply.NetworkError.NoError:
                        failure = reply.errorString()
                    else:
                        failure = read()
                if failure is not None:
                    logger.warning("Artwork request failed: %s", failure)
                    self.changed.emit(QPixmap(), "Artwork unavailable")
                    return
                callback(bytes(data))
            finally:
                reply.deleteLater()

        reply.readyRead.connect(ready_read)
        reply.finished.connect(finished)

    def _search_finished(self, data, track, generation):
        try:
            result = json.loads(data)
            rows = result["results"]
            if not isinstance(rows, list):
                raise ValueError("results must be a list")
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("Invalid artwork search response: %s", exc)
            self.changed.emit(QPixmap(), "Artwork unavailable")
            return
        artist, title = track
        for row in rows:
            if not isinstance(row, dict):
                continue
            if not all(isinstance(row.get(k), str) for k in ("artistName", "trackName", "artworkUrl100")):
                continue
            if (_normalized(row["artistName"]), _normalized(row["trackName"])) != (_normalized(artist), _normalized(title)):
                continue
            url = QUrl(row["artworkUrl100"])
            if url.scheme() == "https" and url.host().endswith(".mzstatic.com") and not url.userInfo():
                url.setPath(url.path().replace("100x100bb", "600x600bb"))
                self._get(url, generation, lambda image: self._image_finished(image, track))
                return
        self._remember(track, QPixmap())
        self.changed.emit(QPixmap(), "No matching artwork")

    def _image_finished(self, data, track):
        pixmap = self._decode(data)
        if pixmap.isNull():
            self.changed.emit(pixmap, "Artwork unavailable")
            return
        self._remember(track, pixmap)
        self.changed.emit(pixmap, "Artwork from iTunes")

    def _remember(self, track, pixmap):
        self._cache[track] = pixmap
        self._cache.move_to_end(track)
        while len(self._cache) > 32:
            self._cache.popitem(last=False)

    @staticmethod
    def _decode(data):
        if len(data) > MAX_ARTWORK_BYTES:
            logger.warning("Artwork exceeds the 2 MiB limit")
            return QPixmap()
        buffer = QBuffer()
        buffer.setData(QByteArray(data))
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buffer)
        size = reader.size()
        if not size.isValid() or size.width() > 4096 or size.height() > 4096:
            logger.warning("Invalid or oversized artwork dimensions")
            return QPixmap()
        if size.width() > 448 or size.height() > 448:
            reader.setScaledSize(size.scaled(448, 448, Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
        if image.isNull():
            logger.warning("Unable to decode artwork: %s", reader.errorString())
        return QPixmap.fromImage(image)
