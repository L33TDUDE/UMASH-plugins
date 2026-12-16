# VERSION: 1.2
# AUTHORS: Umash
# LOGIN: https://bibliotik.me/ | *
#
# Bibliotik (bibliotik.me), a private tracker for ebooks, audiobooks, comics, magazines and
# applications, read from the site's own search page with the login you get by signing in
# from Umash: sign in in the window, then click I'm Signed In. The login is sent only to
# this site, and result links carry none of it. Best-seeded first. Each name is the book's
# title, then its author, year, file type and RETAIL mark when the site shows them.
#
# The first page of results is shown. The search follows Jackett's and Prowlarr's
# Bibliotik indexers, which don't read further pages.

import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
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

    def find_class(self, name):
        """The first element inside this one, of any kind, that has this class."""
        return next((node for node in self.elements() if node.has_class(name)), None)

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


class umash_bibliotik(object):
    url = "https://bibliotik.me"
    name = "Bibliotik"
    domain = "bibliotik.me"
    # The site's category numbers, from Jackett's Bibliotik indexer: 1 applications,
    # 3 audiobooks, 4 comics, 5 ebooks, 7 magazines.
    supported_categories = {
        "all": "",
        "books": "5,3,4,7",
        "software": "1",
    }

    timeout = 25
    # Sent to the sign-in page, which is the site's front page, means signed out.
    sign_in_page = re.compile(r"^/?$")
    # Only a signed-in page has the header bar.
    signed_in = re.compile(r"""id=["']?pre_header\b""")
    download_link = re.compile(r"https://bibliotik\.me/torrents/[^\s#\\]+")
    details_link = re.compile(r"https://bibliotik\.me/torrents/[^\s#\\]+")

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
            # Without a login the site answers HTTP 401 with its sign-in page.
            if error.code == 401:
                signed_out()
            if error.code == 403:
                raise RuntimeError(f"{self.name} refused the request (HTTP 403). If this keeps happening, try signing in again") from None
            if error.code == 429:
                raise RuntimeError(f"{self.name} is limiting requests from this connection. Try again later") from None
            raise RuntimeError(f"{self.name} answered with HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise RuntimeError(f"Couldn't reach {self.name}: {error.reason}") from None
        return unpacked(body, MAX_PAGE)

    def is_signed_in(self, text):
        return self.signed_in.search(text) is not None

    @staticmethod
    def number(text):
        digits = re.sub(r"\D", "", text or "")
        return int(digits) if digits else -1

    @staticmethod
    def date(text):
        """An ISO time such as "2026-12-16T21:05:13Z" or "2026-12-16 21:05:13", read as UTC when no zone is given."""
        found = re.match(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)(?::(\d\d))?\s*(Z|[+-]\d\d:?\d\d)?", (text or "").strip())
        if not found:
            return -1
        year, month, day, hour, minute = (int(part) for part in found.groups()[:5])
        zone = found.group(7)
        offset = timedelta(0)
        if zone and zone != "Z":
            digits = zone[1:].replace(":", "")
            offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:])) * (1 if zone[0] == "+" else -1)
        try:
            return int(datetime(year, month, day, hour, minute, int(found.group(6) or 0), tzinfo=timezone(offset)).timestamp())
        except ValueError:
            return -1

    def categories(self, cat):
        return [number for number in self.supported_categories.get(cat, "").split(",") if number]

    def address(self, words, cat):
        query = urllib.parse.urlencode({"search": words, "orderby": "seeders", "order": "DESC"})
        query += "".join(f"&cat[]={number}" for number in self.categories(cat))
        return f"{self.url}/torrents/?{query}"

    @staticmethod
    def title_of(row, book):
        """"Title by Author 2012 EPUB RETAIL", as Jackett names a result."""
        authors = [node.text() for node in row.elements() if node.has_class("authorLink") and node.text()]
        if not authors:
            authors = [node.text() for node in row.elements() if node.has_class("editorLink") and node.text()]
        name = book.text()
        if authors:
            name += " by " + ", ".join(authors)
        for mark in ("torYear", "torFormat", "torRetail"):
            node = row.find_class(mark)
            if node is not None and node.text():
                name += " " + node.text()
        return " ".join(name.split())

    def results(self, words, cat):
        text = self.fetch(self.address(words, cat)).decode("utf-8", "replace")
        if not self.is_signed_in(text):
            signed_out()
        root = Page(text).root
        table = root.find("table", lambda node: node.get("id") == "torrents_table")
        rows, titled = [], 0
        for row in table.rows() if table is not None else []:
            holder = row.find_class("title")
            book = holder.find("a", lambda a: a.get("href")) if holder is not None else None
            titled += book is not None
            download = row.find("a", lambda a: a.get("title") == "Download" and a.get("href"))
            if book is None or download is None:
                continue
            link = urllib.parse.urljoin(self.url + "/", download.get("href").strip())
            details = urllib.parse.urljoin(self.url + "/", book.get("href").strip())
            # Both addresses must stay on the site: Umash opens the details page and sends the login to the download.
            if not self.download_link.fullmatch(link) or not self.details_link.fullmatch(details):
                continue
            added = row.find_class("t_files_size_added")
            size = added.find("span", lambda span: span.get("data-bytecount")) if added is not None else None
            when = added.find("time", lambda node: node.get("datetime")) if added is not None else None
            seeds, leech = row.find_class("seeders"), row.find_class("leechers")
            rows.append({
                "link": link,
                "name": self.title_of(row, book),
                "size": self.number(size.get("data-bytecount")) if size is not None else -1,
                "seeds": max(self.number(seeds.text()), 0) if seeds is not None else 0,
                "leech": max(self.number(leech.text()), 0) if leech is not None else 0,
                "engine_url": self.url,
                "desc_link": details,
                "pub_date": self.date(when.get("datetime")) if when is not None else -1,
            })
        if titled and not rows:
            raise RuntimeError(f"{self.name}'s results page has changed, so Umash can't read it")
        return rows

    @staticmethod
    def more(page):
        """Tells Umash which page comes next, or 0 at the end of the results."""
        print(f"UMASH_MORE: {page}", file=sys.stderr, flush=True)

    def search(self, what, cat="all"):
        self.headers()
        words = " ".join(urllib.parse.unquote(what).split())
        seen = set()
        for row in self.results(words, cat):
            if row["link"] in seen:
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
