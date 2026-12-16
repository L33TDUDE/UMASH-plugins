# VERSION: 1.2
# AUTHORS: Umash
#
# Torrent9 (torrent9.to), a French public index of movies, TV, music, games, software
# and books. No account and no sign-in: the site's search pages are read directly.
# Best-seeded first, 20 results a page, up to 5 pages. The magnet is on each torrent's
# own page, so it is fetched only when you download one.
#
# The site moves to a new numbered address now and then (www7.torrent9.to today). The
# plugin starts at www.torrent9.to, which the site sends on to the current one, and
# follows redirects only inside torrent9.to. The search follows Jackett's and
# Prowlarr's Torrent9 indexers.

import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from html.parser import HTMLParser

from novaprinter import prettyPrinter

DOMAIN = "torrent9.to"
MAX_PAGE = 8_000_000  # Bytes, before and after un-gzipping.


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


def on_site(link):
    """An HTTPS address on torrent9.to or one of its numbered subdomains."""
    # Anything a browser and Python could read differently is refused: backslashes (a browser
    # treats one as a slash), spaces and control characters, a user name before the host, a port.
    if re.search(r"[\\\s\x00-\x1f\x7f]", link):
        return False
    parts = urllib.parse.urlsplit(link)
    host = (parts.hostname or "").lower()
    if parts.netloc.lower().removesuffix(":443") != host:
        return False
    return parts.scheme == "https" and (host == DOMAIN or host.endswith("." + DOMAIN))


class SameSiteRedirects(urllib.request.HTTPRedirectHandler):
    """Follows the site's own redirects (www to wwwN) and nothing else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not on_site(target):
            raise RuntimeError("Torrent9 sent Umash to another site instead of answering, so the site may have moved")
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


class Page(HTMLParser):
    """Reads a page the way a browser does, closing what the server leaves open
    (a new row ends the one before it)."""

    empty = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    # A new one of these ends the one still open, up to the boundary.
    ends = {"td": ({"td", "th"}, {"tr", "table"}), "th": ({"td", "th"}, {"tr", "table"}), "tr": ({"tr"}, {"table"})}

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


class umash_torrent9(object):
    url = "https://www.torrent9.to"
    name = "Torrent9"
    # The site's own category names, put in front of the search words. "all" searches everything.
    supported_categories = {
        "all": "",
        "books": "ebook",
        "games": "jeux-pc",
        "movies": "films",
        "music": "musique",
        "software": "logiciels",
        "tv": "series",
    }

    # The site sends an empty page to Firefox's user agent (checked December 2026) and answers
    # others, so Umash says what it is instead.
    headers = {"User-Agent": "Mozilla/5.0 (compatible; Umash)", "Accept": "text/html,*/*", "Accept-Encoding": "gzip"}
    pages = 5
    pause = 1.5  # The site answers HTTP 429 to quick requests.
    max_wait = 12  # The longest Retry-After worth waiting for, in seconds.
    timeout = 25
    # The site's best-seeded-first suffix.
    sort = ",trie-seeds-d"
    no_matches = "Aucun torrents disponibles"
    torrent_page = re.compile(r"https://(?:[a-z0-9-]+\.)*torrent9\.to/torrent/\d+/[^/\s?#]*")
    magnet_link = re.compile(r'href="(magnet:\?xt=urn:btih:[^"\s]+)"')
    # Checked last, after the page's text has been read: this line is Umash's only
    # instruction about what to open.
    safe_magnet = re.compile(r"magnet:\?xt=urn:btih:(?:[0-9A-Fa-f]{40}|[A-Za-z2-7]{32})(&[^\s\x00-\x1f\x7f-\x9f]*)?")
    sizes = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}

    def __init__(self):
        self.opener = urllib.request.build_opener(SameSiteRedirects())

    def fetch(self, address, may_wait=True):
        """The page's text and the address it came from, after the site's own redirects."""
        request = urllib.request.Request(address, headers=self.headers)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                body, final = response.read(MAX_PAGE), response.geturl()
        except urllib.error.HTTPError as error:
            if error.headers.get("cf-mitigated") == "challenge":
                raise RuntimeError("Torrent9 is showing a Cloudflare check that Umash can't pass. Try again later") from None
            if error.code == 429:
                # The site allows about four requests in ten seconds and says how long to wait.
                wait = self.number(error.headers.get("Retry-After"))
                if may_wait and 0 < wait <= self.max_wait:
                    time.sleep(wait + 1)  # A second more, as asking at the very end is still turned away.
                    return self.fetch(address, may_wait=False)
                raise RuntimeError("Torrent9 is limiting requests from this connection. Try again in a minute") from None
            raise RuntimeError(f"Torrent9 answered with HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise RuntimeError(f"Couldn't reach Torrent9: {error.reason}") from None
        body = unpacked(body, MAX_PAGE)
        if not body.strip():
            # The site answers HTTP 200 with nothing in it when it turns a request away.
            raise RuntimeError("Torrent9 sent an empty page, which it does when limiting or refusing a request. Try again in a minute")
        return body.decode("utf-8", "replace"), final

    @staticmethod
    def slug(words):
        """The site's search address holds the words joined by hyphens."""
        return "-".join(re.findall(r"[^\W_]+", words.lower()))

    def size(self, text):
        """Bytes, from the site's French sizes such as "5.8Go" or "700Mo"."""
        found = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([KMGT]?)[oB]", (text or "").replace("\xa0", " ").strip(), re.I)
        if not found:
            return -1
        return int(float(found.group(1).replace(",", ".")) * self.sizes[found.group(2).upper()])

    @staticmethod
    def number(text):
        digits = re.sub(r"\D", "", text or "")
        return int(digits) if digits else -1

    @staticmethod
    def date(text):
        try:
            return int(datetime.strptime((text or "").strip(), "%d/%m/%Y").replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            return -1

    def address(self, words, cat, page):
        category = self.supported_categories.get(cat, "")
        path = "/search_torrent/" + (category + "/" if category else "")
        slug = urllib.parse.quote(self.slug(words), safe="-")
        # Page 1 has its own form of address; later pages are ".../page-N".
        tail = slug + ".html" + self.sort if page == 1 else f"{slug}/page-{page}{self.sort}"
        return self.url + path + tail

    def results(self, words, cat, page):
        text, final = self.fetch(self.address(words, cat, page))
        table = Page(text).root.find("table", lambda node: node.has_class("cust-table"))
        changed = RuntimeError("Torrent9's results page has changed, so Umash can't read it")
        if table is None:
            # A search with no matches has no table, only this message.
            if self.no_matches in text:
                return [], False
            raise changed
        rows, listed = [], 0
        for row in (node for node in table.elements() if node.tag == "tr"):
            cells = row.cells()
            link = cells[0].find("a", lambda node: node.get("href").startswith("/torrent/")) if len(cells) >= 5 else None
            if link is None or cells[0].tag == "th":
                continue
            listed += 1
            href = urllib.parse.urljoin(final, link.get("href"))
            if not self.torrent_page.fullmatch(href):
                continue
            rows.append({
                "link": href,
                "name": " ".join((link.get("title") or link.text()).split()),
                "size": self.size(cells[2].text()),
                "seeds": max(self.number(cells[3].text()), 0),
                "leech": max(self.number(cells[4].text()), 0),
                "engine_url": self.url,
                "desc_link": href,
                "pub_date": self.date(cells[1].text()),
            })
        if listed and not rows:
            raise changed
        return rows, bool(rows) and f"/page-{page + 1}" in text

    @staticmethod
    def more(page):
        """Tells Umash which page comes next, or 0 at the end of the results."""
        print(f"UMASH_MORE: {page}", file=sys.stderr, flush=True)

    @staticmethod
    def setting(name, default):
        try:
            return max(1, int(os.environ.get(name, "")))
        except ValueError:
            return default

    def search(self, what, cat="all"):
        words = " ".join(urllib.parse.unquote(what).split())
        if not self.slug(words):
            self.more(0)
            return
        first = self.setting("UMASH_START_PAGE", 1)
        seen = set()
        for page in range(first, first + self.setting("UMASH_MAX_PAGES", self.pages)):
            if page > first:
                time.sleep(self.pause)
            try:
                rows, more = self.results(words, cat, page)
            except RuntimeError:
                # Keep what the earlier pages found. Load More picks up from here.
                if page > first:
                    return
                raise
            fresh = [row for row in rows if row["link"] not in seen]
            seen.update(row["link"] for row in fresh)
            for row in fresh:
                prettyPrinter(row)
            if not fresh or not more or page >= self.pages:
                self.more(0)
                return
            self.more(page + 1)

    def download_torrent(self, info):
        """Reads the magnet from the torrent's own page, on this site only."""
        if not self.torrent_page.fullmatch(info):
            raise RuntimeError("That isn't a Torrent9 torrent page, so Umash didn't open it")
        text, _ = self.fetch(info)
        found = self.magnet_link.search(text)
        # Only "&amp;" is undone: a full HTML unescape would also read "&reg" and the like inside a magnet.
        magnet = found.group(1).replace("&amp;", "&") if found else ""
        if not self.safe_magnet.fullmatch(magnet):
            raise RuntimeError("Torrent9's page has no magnet, or one that looks wrong")
        print(magnet + " " + info)
