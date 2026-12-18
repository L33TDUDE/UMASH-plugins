# VERSION: 1.0
# AUTHORS: Umash
# LOGIN: https://www.empornium.sx/login | *
#
# Empornium (empornium.sx, "EMP"), an adult private tracker, with the login you get
# by signing in from Umash: sign in in the window (with your 2FA code if you use
# one), then click I'm Signed In. The login is sent only to this site, and result
# links carry none of it. Nothing is searched while adult content is hidden.
#
# The site runs Luminance, a Gazelle relative. Search reads the site's own search
# page (torrents.php), the way Jackett's and Prowlarr's Empornium indexers do:
# newest first, 3 pages at a time, with Load More. The site forces www., so the
# plugin uses www.empornium.sx.
#
# Written from Jackett's and Prowlarr's selectors (cells are read by position, as
# they do) and checked against a mock site; no real account has run it yet. The
# upload time is read as GMT (the site shows it in the account's own time zone, so
# it may be off by that much), and Load More follows the search page's own
# "page=" links.

import gzip
import html
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser

from helpers import _headers
from novaprinter import prettyPrinter

SIGNED_OUT = 4  # Umash's "this plugin needs signing in again".

# The search page's columns, counted from 1 as Jackett counts them.
DATE, SIZE, SEEDS, LEECH = 5, 6, 8, 9


def signed_out():
    sys.exit(SIGNED_OUT)


def plain_size(text):
    """"1,378.21 MB" as "1378.21 MB": the runtime stops reading at a comma."""
    return re.sub(r"(?<=\d)[,\s](?=\d)", "", " ".join(text.split()))


def is_sign_in_page(data):
    text = data[:40000].decode("utf-8", "replace").lower()
    return 'id="loginform"' in text or "<title>login" in text


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """The site sends anyone not signed in to /login. Nothing is followed, so the
    login can't reach another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if "login" in newurl.lower():
            signed_out()
        raise RuntimeError(f"{self.site} sent Umash to another page instead of answering, so the site may have changed")


class Rows(HTMLParser):
    """The search page's results table (table#torrent_table, one tr.torrent row...
    per torrent), read from the server's own HTML: it doesn't close its cells, so
    cells are counted from their opening tags."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.col = 0
        self.title = False
        self.depth = 0  # Tables inside the row's cells.

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        href = attrs.get("href") or ""
        if tag == "tr" and self.row is None and (attrs.get("class") or "").startswith("torrent row"):
            self.row = {"title": "", "id": "", "dl": "", "date": "", "free": False, "cells": {}}
            self.col = self.depth = 0
            return
        if self.row is None:
            return
        if tag == "table":
            self.depth += 1
        elif tag == "td" and self.depth == 0:
            self.col += 1
        elif tag == "a":
            found = re.match(r"/?torrents\.php\?id=(\d+)", href)
            if found:
                self.row["id"] = self.row["id"] or found.group(1)
                self.title = not self.row["title"].strip()
            found = re.match(r"/?torrents\.php\?action=download&(?:amp;)?id=(\d+)", href)
            if found and not self.row["dl"]:
                self.row["dl"] = found.group(1)
        elif tag == "span":
            if self.col == DATE and self.depth == 0 and attrs.get("title") and not self.row["date"]:
                self.row["date"] = attrs["title"]
            if "icon" in (attrs.get("class") or "").split() and "freeleech" in (attrs.get("title") or "").lower():
                self.row["free"] = True
        elif tag == "img" and (attrs.get("alt") or "").lower() == "freeleech":
            self.row["free"] = True

    def handle_endtag(self, tag):
        if self.row is None:
            return
        if tag == "a":
            self.title = False
        elif tag == "table":
            self.depth -= 1
        elif tag == "tr" and self.depth <= 0:
            if self.row["dl"] and self.row["title"].strip():
                self.rows.append(self.row)
            self.row = None
            self.depth = 0

    def handle_data(self, data):
        if self.row is None:
            return
        if self.title:
            self.row["title"] += data
        if self.col in (SIZE, SEEDS, LEECH) and self.depth == 0:
            self.row["cells"][self.col] = self.row["cells"].get(self.col, "") + data


class umash_empornium(object):
    url = "https://www.empornium.sx"
    name = "Empornium"
    # Every section is adult, so there is one search: all of them.
    supported_categories = {"all": ""}

    pages = 3
    pause = 2.1  # Between requests: the site isn't known to say how fast is too fast.
    timeout = 25
    download_path = re.compile(r"/torrents\.php\?action=download&id=\d+")

    def __init__(self):
        NoRedirects.site = self.name
        self.opener = urllib.request.build_opener(NoRedirects)

    def headers(self):
        cookie = os.environ.get("UMASH_LOGIN_COOKIE", "").strip()
        if not cookie:
            signed_out()
        headers = {"Cookie": cookie, "Accept-Encoding": "gzip"}
        # The sign-in window's browser identity, so the login stays valid.
        headers["User-Agent"] = os.environ.get("UMASH_LOGIN_USER_AGENT", "") or _headers["User-Agent"]
        return headers

    def fetch(self, address):
        """Errors never include the login."""
        request = urllib.request.Request(address, headers=self.headers())
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read()
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise RuntimeError(f"{self.name} refused the request (HTTP {error.code}). If this keeps happening, try signing in again") from None
            if error.code == 429:
                raise RuntimeError(f"{self.name} is limiting requests from this connection. Try again later") from None
            raise RuntimeError(f"{self.name} answered with HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise RuntimeError(f"Couldn't reach {self.name}: {error.reason}") from None
        return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data

    def page_address(self, words, page):
        # Jackett's request: the words go in "title", "searchtext" stays empty.
        params = [("searchtext", ""), ("title", words), ("order_by", "time"), ("order_way", "desc"),
                  ("action", "advanced"), ("filter_freeleech", ""), ("filelist", ""), ("taglist", ""), ("page", page)]
        return f"{self.url}/torrents.php?" + urllib.parse.urlencode(params)

    @staticmethod
    def page_date(text):
        """"Nov 09 2026, 10:32", from the time's tooltip, read as GMT."""
        try:
            return int(datetime.strptime(" ".join(text.split()), "%b %d %Y, %H:%M").replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            return -1

    @staticmethod
    def count(text):
        text = (text or "").strip().replace(",", "")
        return int(text) if text.isdigit() else -1

    def page_rows(self, data):
        parser = Rows()
        parser.feed(data.decode("utf-8", "replace"))
        rows = []
        for found in parser.rows:
            tid = found["dl"]
            cells = found["cells"]
            name = " ".join(found["title"].split())
            if found["free"]:
                name += " [FreeLeech]"
            rows.append({
                "id": tid,
                "link": f"{self.url}/torrents.php?action=download&id={tid}",
                "name": name,
                "size": plain_size(cells.get(SIZE, "")) or "-1",
                "seeds": self.count(cells.get(SEEDS)),
                "leech": self.count(cells.get(LEECH)),
                "engine_url": self.url,
                "desc_link": f"{self.url}/torrents.php?id={found['id'] or tid}",
                "pub_date": self.page_date(found["date"]),
            })
        return rows

    def results(self, words, page):
        """One page of results, and whether there are more."""
        data = self.fetch(self.page_address(words, page))
        if is_sign_in_page(data):
            signed_out()
        text = data.decode("utf-8", "replace")
        rows = self.page_rows(data)
        # Download links but no rows it can read: the layout changed. No links: no results.
        if not rows and "action=download" in text:
            raise RuntimeError(f"{self.name}'s search page has changed, so Umash can't read it")
        return rows, re.search(rf"[?&;]page={page + 1}(?!\d)", text) is not None

    @staticmethod
    def more(page):
        print(f"UMASH_MORE: {page}", file=sys.stderr, flush=True)

    @staticmethod
    def setting(name, default):
        try:
            return max(1, int(os.environ.get(name, "")))
        except ValueError:
            return default

    def search(self, what, cat="all"):
        # An adult-only site: with adult content hidden, nothing is asked.
        if os.environ.get("UMASH_HIDE_ADULT") == "1":
            self.more(0)
            return
        self.headers()
        words = " ".join(urllib.parse.unquote(what).split())
        first = self.setting("UMASH_START_PAGE", 1)
        seen = set()
        for page in range(first, first + self.setting("UMASH_MAX_PAGES", self.pages)):
            if page > first:
                time.sleep(self.pause)
            try:
                rows, has_more = self.results(words, page)
            except RuntimeError:
                if page > first:
                    self.more(page)  # Keep what the earlier pages found. Load More picks up from here.
                    return
                raise
            for row in rows:
                if row["id"] not in seen:
                    seen.add(row["id"])
                    prettyPrinter({key: value for key, value in row.items() if key != "id"})
            self.more(page + 1 if has_more and rows else 0)
            if not (has_more and rows):
                return

    def download_torrent(self, info):
        """Sends the login only to this site's own download address."""
        self.headers()
        if not info.startswith(self.url + "/") or not self.download_path.fullmatch(info[len(self.url):]):
            raise RuntimeError(f"That isn't a {self.name} download link, so Umash didn't send your login to it")
        try:
            data = self.fetch(info)
        except RuntimeError:
            data = b""  # The site may want the keys on the link: the torrent's page has them.
        if not data.startswith(b"d"):
            if is_sign_in_page(data):
                signed_out()
            tid = info.rsplit("=", 1)[1]
            page = self.fetch(f"{self.url}/torrents.php?id={tid}")
            if is_sign_in_page(page):
                signed_out()
            found = re.search(r'href="/?(torrents\.php\?action=download&(?:amp;)?id=' + tid + r'(?:&(?:amp;)?[A-Za-z_]+=[A-Za-z0-9]+)*)"',
                              page.decode("utf-8", "replace"))
            if found:
                data = self.fetch(f"{self.url}/" + html.unescape(found.group(1)))
        if not data.startswith(b"d"):
            if is_sign_in_page(data):
                signed_out()
            raise RuntimeError(f"{self.name} didn't send a torrent file for this result")
        handle, path = tempfile.mkstemp(suffix=".torrent")
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        print(path + " " + info)
