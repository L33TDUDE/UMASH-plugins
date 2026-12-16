# VERSION: 1.1
# AUTHORS: Umash
# SETTING: apikey | secret required | API key | On DigitalCore, open your Settings page, choose the Security tab and generate an API key. | https://digitalcore.club/
#
# DigitalCore (digitalcore.club), a private general and 0day tracker, through the site's
# own API with your API key, the way Jackett's and Prowlarr's DigitalCore (API) indexers
# search it. Up to 100 results, best-seeded first, with freeleech marked and adult
# material left out when adult content is off. The key travels only in a request header
# to this site: result links carry no key, and the key is added again only when a torrent
# file is downloaded.
#
# The API has no further pages that Jackett or Prowlarr use, so this plugin shows the
# first 100 results of a search.

import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from helpers import _headers
from novaprinter import prettyPrinter


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """The key is sent in a header, so nothing may redirect it elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"DigitalCore answered with a redirect (HTTP {code}), so Umash stopped")


class umash_digitalcore(object):
    url = "https://digitalcore.club"
    name = "DigitalCore"
    # The site's category numbers, from Jackett's DigitalCore (API) indexer.
    supported_categories = {
        "all": "",
        "books": "44,28",
        "games": "25,27,26,43",
        "movies": "2,1,5,6,4,3,38,7",
        "music": "22,23,24,29,39,40",
        "software": "18,20,21,33",
        "tv": "10,11,8,9,13,14,12,15",
        "xxx": "30,31,32,34,35,36,37,41,42",
    }
    # Everything else the site lists: unknown (17) and the adult sections.
    other_categories = {"17"}
    adult_categories = {"30", "31", "32", "34", "35", "36", "37", "41", "42"}

    limit = 100
    timeout = 25
    download_path = re.compile(r"/api/v1/torrents/download/(\d+)")
    # The site shows its times in Eastern European Time, as Jackett reads them.
    site_zone = timezone(timedelta(hours=2))

    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirects)

    def key(self):
        key = os.environ.get("UMASH_SETTING_APIKEY", "").strip()
        if not key:
            raise RuntimeError("DigitalCore needs your API key: add it in the plugin's Settings")
        return key

    def fetch(self, address):
        """Sends the key only to this site. Errors never include it."""
        request = urllib.request.Request(address, headers={**_headers, "X-API-KEY": self.key(), "Accept": "application/json, */*"})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return response.read(20_000_000)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise RuntimeError("DigitalCore refused the API key. Check it in the plugin's Settings") from None
            if error.code == 429:
                raise RuntimeError("DigitalCore is limiting requests from this connection. Try again later") from None
            raise RuntimeError(f"DigitalCore answered with HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise RuntimeError(f"Couldn't reach DigitalCore: {error.reason}") from None

    def categories(self, cat):
        """The category numbers to ask for, leaving out adult ones when adult content is off."""
        wanted = [number for number in self.supported_categories.get(cat, "").split(",") if number]
        if not wanted:
            wanted = [number for key, value in self.supported_categories.items() if key != "xxx" for number in value.split(",") if number]
            wanted += sorted(self.other_categories)
            if os.environ.get("UMASH_HIDE_ADULT") != "1":
                wanted += sorted(self.adult_categories, key=int)
        return wanted

    def address(self, words, cat):
        # The same questions Jackett asks: dead torrents are included and sorted last by seeders.
        query = "&".join(f"categories[]={number}" for number in self.categories(cat))
        query += "&" + urllib.parse.urlencode({
            "dead": "true", "extendedDead": "true", "extendedSearch": "false", "freeleech": "false",
            "index": 0, "limit": self.limit, "order": "desc", "p2p": "", "page": "search",
            "searchText": words, "section": "all", "sort": "up", "stereoscopic": "false",
            "unrar": "", "watchview": "false",
        })
        return f"{self.url}/api/v1/torrents?{query}"

    @staticmethod
    def number(value):
        """A whole number from the API, or -1."""
        if isinstance(value, bool):
            return -1
        if isinstance(value, (int, float)):
            return int(value)
        text = str(value or "").strip()
        return int(text) if text.isdigit() else -1

    def date(self, text):
        try:
            return int(datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S").replace(tzinfo=self.site_zone).timestamp())
        except ValueError:
            return -1

    @staticmethod
    def more(page):
        """Tells Umash which page comes next, or 0 at the end of the results."""
        print(f"UMASH_MORE: {page}", file=sys.stderr, flush=True)

    def search(self, what, cat="all"):
        # The adult category only exists while adult content is shown; hidden, nothing is asked.
        if cat == "xxx" and os.environ.get("UMASH_HIDE_ADULT") == "1":
            return
        self.key()
        words = " ".join(urllib.parse.unquote(what).split())
        body = self.fetch(self.address(words, cat))
        try:
            found = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            found = None
        if not isinstance(found, list):
            raise RuntimeError("DigitalCore sent something other than search results, so the site may have changed")
        hiding = os.environ.get("UMASH_HIDE_ADULT") == "1"
        seen = set()
        for item in found:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id", "")).strip()
            name = " ".join(str(item.get("name") or "").split())
            if not tid.isdigit() or not name or tid in seen:
                continue
            if hiding and str(item.get("category", "")) in self.adult_categories:
                continue
            seen.add(tid)
            # The site's field is spelled "frileech": 1 means free to download.
            if str(item.get("frileech")) == "1":
                name += " [FreeLeech]"
            prettyPrinter({
                "link": f"{self.url}/api/v1/torrents/download/{tid}",
                "name": name,
                "size": max(self.number(item.get("size")), -1),
                "seeds": self.number(item.get("seeders")),
                "leech": self.number(item.get("leechers")),
                "engine_url": self.url,
                "desc_link": f"{self.url}/torrent/{tid}/",
                "pub_date": self.date(item.get("added")),
            })
        self.more(0)

    def download_torrent(self, info):
        """Sends the key only to this site's own download address."""
        self.key()
        if not info.startswith(self.url + "/") or not self.download_path.fullmatch(info[len(self.url):]):
            raise RuntimeError("That isn't a DigitalCore download link, so Umash didn't send your API key to it")
        data = self.fetch(info)
        if not data.startswith(b"d"):
            raise RuntimeError("DigitalCore didn't send a torrent file for this result")
        handle, path = tempfile.mkstemp(suffix=".torrent")
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        print(path + " " + info)
