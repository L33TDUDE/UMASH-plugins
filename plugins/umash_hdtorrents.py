# VERSION: 1.3
# AUTHORS: Umash
# LOGIN: https://hd-torrents.org/login.php | *
#
# HD-Torrents (hd-torrents.org), a private tracker for HD movies, TV shows and music
# video, read from the site's own search page with the login you get by signing in from
# Umash: sign in in the window, then click I'm Signed In. The login is sent only to this
# site, and result links carry none of it. Best-seeded first, with freeleech marked and
# the adult section left out when adult content is off.
#
# The first page of results is shown (50 by default; set "Torrents per page" to 100 on
# your HD-Torrents profile for more). The search follows Jackett's and Prowlarr's
# HD-Torrents indexers, which don't read further pages.

import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from html.parser import HTMLParser

from novaprinter import prettyPrinter

SIGNED_OUT = 4  # Umash's "this plugin needs signing in again".
MAX_PAGE = 20_000_000  # Bytes, before and after un-gzipping.


def signed_out():
    sys.exit(SIGNED_OUT)


def on_site(link, domain):
    """An HTTPS address on the site or one of its subdomains."""
    # Anything a browser and Python could read differently is refused: backslashes (a browser
    # treats one as a slash), spaces and control characters, a user name before the host, a port.
    if re.search(r"[\\\s\x00-\x1f\x7f]", link):
        return False
    parts = urllib.parse.urlsplit(link)
    host = (parts.hostname or "").lower()
    if parts.netloc.lower().removesuffix(":443") != host:
        return False
    return parts.scheme == "https" and (host == domain or host.endswith("." + domain))


def unpacked(body, limit):
    """The body, un-gzipped if it is. A page that would grow past the limit once unpacked
    (or isn't a whole gzip stream) is refused rather than filling memory."""
    if body[:2] != b"\x1f\x8b":
        return body
    inflater = zlib.decompressobj(31)
    try:
        out = inflater.decompress(body, limit)
    except zlib.error:
        raise RuntimeError("The site sent a damaged page, so Umash didn't read it") from None
    if inflater.unconsumed_tail or not inflater.eof:
        raise RuntimeError("The site sent a page that is too large or damaged, so Umash didn't read it")
    return out


class SameSiteRedirects(urllib.request.HTTPRedirectHandler):
    """Follows the site's own redirects. Nothing else is followed, so the login can't
    reach another address. Being sent to the sign-in page means signed out."""

    def __init__(self, site):
        super().__init__()
        self.site = site

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if self.site.sign_in_page.search(urllib.parse.urlsplit(target).path):
            signed_out()
        if not on_site(target, self.site.domain):
            raise RuntimeError(f"{self.site.name} sent Umash to another site instead of answering, so the site may have changed")
        return super().redirect_request(req, fp, code, msg, headers, target)


class Node(object):
    """One element of a page, with what is inside it."""

    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = attrs
        self.children = []

    def get(self, name):
        return self.attrs.get(name) or ""

    def has_class(self, name):
        return name in self.get("class").split()

    def elements(self):
        """Every element inside this one, in page order."""
        stack = [child for child in reversed(self.children) if isinstance(child, Node)]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(child for child in reversed(node.children) if isinstance(child, Node))

    def find_all(self, tag, test=None):
        return [node for node in self.elements() if node.tag == tag and (test is None or test(node))]

    def find(self, tag, test=None):
        return next((node for node in self.elements() if node.tag == tag and (test is None or test(node))), None)

    def text(self):
        parts = []
        stack = [self]
        while stack:
            item = stack.pop()
            if isinstance(item, Node):
                stack.extend(reversed(item.children))
            else:
                parts.append(item)
        return " ".join("".join(parts).split())

    def cells(self):
        return [child for child in self.children if isinstance(child, Node) and child.tag in ("td", "th")]

    def rows(self):
        """The table rows that belong to this table itself, not to one nested inside it."""
        found = []
        for child in self.children:
            if isinstance(child, Node):
                if child.tag == "tr":
                    found.append(child)
                elif child.tag in ("tbody", "thead", "tfoot"):
                    found.extend(row for row in child.children if isinstance(row, Node) and row.tag == "tr")
        return found


class Page(HTMLParser):
    """Reads a page the way a browser does, closing what the server leaves open,
    such as </td> and </tr>."""

    empty = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    # A new one of these ends the one still open, up to the boundary.
    ends = {"td": ({"td", "th"}, {"tr", "table"}), "th": ({"td", "th"}, {"tr", "table"}),
            "tr": ({"tr"}, {"table"}), "tbody": ({"tbody", "thead", "tfoot"}, {"table"}),
            "thead": ({"tbody", "thead", "tfoot"}, {"table"})}

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.root = Node("#page", {})
        self.stack = [self.root]
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in self.ends:
            closing, boundary = self.ends[tag]
            for index in range(len(self.stack) - 1, 0, -1):
                name = self.stack[index].tag
                if name in boundary:
                    break
                if name in closing:
                    del self.stack[index:]
                    break
        node = Node(tag, {name: value or "" for name, value in attrs})
        self.stack[-1].children.append(node)
        if tag not in self.empty:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.empty and self.stack[-1].tag == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            name = self.stack[index].tag
            if name == tag:
                del self.stack[index:]
                return
            # A stray end tag doesn't reach out of a table.
            if name == "table":
                return

    def handle_data(self, data):
        if self.stack[-1].tag not in ("script", "style"):
            self.stack[-1].children.append(data)


class umash_hdtorrents(object):
    url = "https://hd-torrents.org"
    name = "HD-Torrents"
    domain = "hd-torrents.org"
    # The site's category numbers, from Jackett's HD-Torrents indexer. The site has no
    # books, games, software or anime sections.
    supported_categories = {
        "all": "",
        "movies": "70,1,71,2,5,3,64,63",
        "music": "44,61,62,57,45,66",
        "tv": "72,59,73,60,30,38,65",
        "xxx": "58,78,74,48,47,67",
    }
    adult_categories = {"58", "78", "74", "48", "47", "67"}

    timeout = 25
    sign_in_page = re.compile(r"/login\.php$", re.I)
    # Only a signed-in page has the log out link.
    signed_in = "logout.php?check_hash="
    download_link = re.compile(r"https://hd-torrents\.org/download\.php\?id=[0-9A-Za-z]+(?:&[^\s#\\]*)?")
    details_link = re.compile(r"https://hd-torrents\.org/details\.php\?id=[0-9A-Za-z]+(?:&[^\s#\\]*)?")
    units = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}

    def __init__(self):
        self.opener = urllib.request.build_opener(SameSiteRedirects(self))

    def headers(self):
        cookie = os.environ.get("UMASH_LOGIN_COOKIE", "").strip()
        if not cookie:
            signed_out()
        headers = {"Cookie": cookie, "Accept": "text/html,application/xhtml+xml,*/*", "Accept-Encoding": "gzip"}
        agent = os.environ.get("UMASH_LOGIN_USER_AGENT", "")
        if agent:
            headers["User-Agent"] = agent
        return headers

    def fetch(self, address):
        """Sends the login only to the site itself. Errors never include it."""
        if not on_site(address, self.domain):
            raise RuntimeError(f"That isn't a {self.name} address, so Umash didn't send your login to it")
        request = urllib.request.Request(address, headers=self.headers())
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                body = response.read(MAX_PAGE)
        except urllib.error.HTTPError as error:
            # A Cloudflare check: signing in again in the window passes it.
            if error.headers.get("cf-mitigated") == "challenge":
                signed_out()
            if error.code in (401, 403):
                raise RuntimeError(f"{self.name} refused the request (HTTP {error.code}). If this keeps happening, try signing in again") from None
            if error.code == 429:
                raise RuntimeError(f"{self.name} is limiting requests from this connection. Try again later") from None
            raise RuntimeError(f"{self.name} answered with HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise RuntimeError(f"Couldn't reach {self.name}: {error.reason}") from None
        return unpacked(body, MAX_PAGE)

    def is_signed_in(self, text):
        return self.signed_in in text

    def size(self, text):
        """Bytes, from "52.31 GB" and the like."""
        found = re.search(r"(\d+(?:[.,]\d+)?)\s*([KMGT]?)i?B", (text or "").replace("\xa0", " "), re.I)
        if not found:
            return -1
        return int(float(found.group(1).replace(",", ".")) * self.units[found.group(2).upper()])

    @staticmethod
    def number(text):
        digits = re.sub(r"\D", "", text or "")
        return int(digits) if digits else -1

    @staticmethod
    def date(text):
        """"21:05:13  16/12/2026". The site shows times in the zone set on your profile,
        which Umash can't see, so this reads them as UTC."""
        found = re.search(r"(\d\d):(\d\d):(\d\d)\s+(\d\d)/(\d\d)/(\d{4})", text or "")
        if not found:
            return -1
        hour, minute, second, day, month, year = (int(part) for part in found.groups())
        try:
            return int(datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp())
        except ValueError:
            return -1

    def categories(self, cat):
        """The category numbers to ask for, leaving out the adult section when it's off."""
        wanted = [number for number in self.supported_categories.get(cat, "").split(",") if number]
        if not wanted:
            wanted = [number for key, value in self.supported_categories.items() if key != "xxx" for number in value.split(",") if number]
            if os.environ.get("UMASH_HIDE_ADULT") != "1":
                wanted += sorted(self.adult_categories, key=int)
        return wanted

    def address(self, words, cat):
        # As Jackett asks: dots are spaces, and parentheses are percent-encoded (urlencode does it),
        # which the site's request filter needs. Order is by seeders, best first.
        words = " ".join(words.replace(".", " ").split())
        query = urllib.parse.urlencode({"search": words, "active": 0, "options": 0, "order": "seeds", "by": "DESC"})
        query += "".join(f"&category[]={number}" for number in self.categories(cat))
        return f"{self.url}/torrents.php?{query}"

    def results(self, words, cat):
        text = self.fetch(self.address(words, cat)).decode("utf-8", "replace")
        if not self.is_signed_in(text):
            signed_out()
        root = Page(text).root
        rows = []
        for table in root.find_all("table", lambda node: node.has_class("mainblockcontenttt")):
            for row in table.rows():
                cells = row.cells()
                title = next((a for a in row.find_all("a", lambda a: a.get("href").startswith("details.php?id=")) if a.text()), None)
                download = row.find("a", lambda a: a.get("href").startswith("download.php?id="))
                # The header row has neither link. A result row has its date (7th) and size (8th)
                # cells, then the seeds, leechers and completed counts as the last three.
                if title is None or download is None or len(cells) < 11:
                    continue
                link = urllib.parse.urljoin(self.url + "/", download.get("href").strip())
                details = urllib.parse.urljoin(self.url + "/", title.get("href").strip())
                # Both addresses must stay on the site: Umash opens the details page and sends the login to the download.
                if not self.download_link.fullmatch(link) or not self.details_link.fullmatch(details):
                    continue
                category = row.find("a", lambda a: a.get("href").startswith("torrents.php?category="))
                shown = urllib.parse.parse_qs(urllib.parse.urlsplit(category.get("href")).query).get("category", [""])[0] if category else ""
                free = any(img.get("src").endswith(("free.png", "no_ratio.png")) for img in row.find_all("img"))
                rows.append({
                    "link": link,
                    "name": " ".join(title.text().split()) + (" [FreeLeech]" if free else ""),
                    "size": self.size(cells[7].text()),
                    "seeds": max(self.number(cells[-3].text()), 0),
                    "leech": max(self.number(cells[-2].text()), 0),
                    "engine_url": self.url,
                    "desc_link": details,
                    "pub_date": self.date(cells[6].text()),
                    "adult": shown in self.adult_categories,
                })
        if not rows and "details.php?id=" in text:
            raise RuntimeError(f"{self.name}'s results page has changed, so Umash can't read it")
        return rows

    @staticmethod
    def more(page):
        """Tells Umash which page comes next, or 0 at the end of the results."""
        print(f"UMASH_MORE: {page}", file=sys.stderr, flush=True)

    def search(self, what, cat="all"):
        # The adult category only exists while adult content is shown; hidden, nothing is asked.
        if cat == "xxx" and os.environ.get("UMASH_HIDE_ADULT") == "1":
            return
        self.headers()
        words = " ".join(urllib.parse.unquote(what).split())
        hiding = os.environ.get("UMASH_HIDE_ADULT") == "1"
        seen = set()
        for row in self.results(words, cat):
            adult = row.pop("adult")
            if row["link"] in seen or (hiding and adult):
                continue
            seen.add(row["link"])
            prettyPrinter(row)
        self.more(0)

    def download_torrent(self, info):
        """Sends the login only to this site's own download addresses."""
        self.headers()
        if not self.download_link.fullmatch(info):
            raise RuntimeError(f"That isn't a {self.name} download link, so Umash didn't send your login to it")
        data = self.fetch(info)
        if not data.startswith(b"d"):
            # A page instead of a torrent: the sign-in page means signing in again.
            if not self.is_signed_in(data[:400000].decode("utf-8", "replace")):
                signed_out()
            raise RuntimeError(f"{self.name} didn't send a torrent file for this result")
        handle, path = tempfile.mkstemp(suffix=".torrent")
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        print(path + " " + info)
