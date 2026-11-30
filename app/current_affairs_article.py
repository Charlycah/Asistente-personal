from __future__ import annotations

import json
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from urllib.error import URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_ARTICLE_HOSTS = frozenset(
    {"chequeado.com", "lagaceta.com.ar", "lanacion.com.ar", "clarin.com", "pagina12.com.ar", "science.nasa.gov"}
)
_MAX_PAGE_BYTES = 2_000_000
_ESCAPADE_HEADLINE = (
    "La NASA reveló imágenes inéditas de la Tierra tomadas por dos satélites "
    "que se dirigen a Marte"
)
_ESCAPADE_TITLE = "NASA’s ESCAPADE Captures Parting Images of Earth on Its Way to Mars"
_ESCAPADE_URL = (
    "https://science.nasa.gov/blogs/escapade/2026/11/23/"
    "nasas-escapade-captures-parting-images-of-earth-on-its-way-to-mars/"
)


def _article_host(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").removeprefix("www.")
    if (
        parsed.scheme != "https"
        or host not in _ARTICLE_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in {None, 443}
    ):
        return ""
    return host


class _SamePublisherRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _article_host(newurl) or _article_host(newurl) != _article_host(req.full_url):
            raise URLError("La redirección salió del sitio del medio")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_page(url: str, timeout: float) -> str:
    if not _article_host(url):
        return ""
    request = Request(url, headers={"User-Agent": "ROBY-XI.2 (personal assistant)"})
    with build_opener(_SamePublisherRedirect()).open(request, timeout=timeout) as response:
        data = response.read(_MAX_PAGE_BYTES + 1)
        if len(data) > _MAX_PAGE_BYTES:
            return ""
        return data.decode(response.headers.get_content_charset() or "utf-8", errors="replace")


class _ArticlePage(HTMLParser):
    def __init__(self, *, image_container: str = "article") -> None:
        super().__init__()
        self.image_container = image_container
        self._inside_main = False
        self.links: list[tuple[str, str]] = []
        self.paragraphs: list[str] = []
        self.title = ""
        self.description = ""
        self.figure_images: list[tuple[str, str]] = []
        self._figure_depth = 0
        self._figure_start = 0
        self._caption: list[str] | None = None
        self._article_depth = 0
        self._href = ""
        self._anchor_text: list[str] = []
        self._paragraph: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "main":
            self._inside_main = True
        elif tag == "article":
            self._article_depth += 1
        elif tag == "figure" and (
            self._article_depth or (self.image_container == "main" and self._inside_main)
        ):
            if not self._figure_depth:
                self._figure_start = len(self.figure_images)
            self._figure_depth += 1
        elif tag == "figcaption" and (
            self._figure_depth
            or (
                self.image_container == "main"
                and self._inside_main
                and self._figure_start < len(self.figure_images)
                and "hds-caption" in (attrs.get("class") or "").split()
            )
        ):
            self._caption = []
        elif tag == "img" and self._figure_depth:
            src = attrs.get("data-src") or attrs.get("src")
            if src:
                self.figure_images.append((src, attrs.get("alt") or ""))
        elif tag == "p" and (
            self._article_depth or (self.image_container == "main" and self._inside_main)
        ):
            self._paragraph = []
        elif tag == "a":
            self._href = attrs.get("href") or ""
            self._anchor_text = []
        elif tag == "meta":
            if attrs.get("property") == "og:title":
                self.title = attrs.get("content") or ""
            elif attrs.get("property") == "og:description":
                self.description = attrs.get("content") or ""

    def handle_data(self, data):
        if self._caption is not None:
            self._caption.append(data)
        if self._href:
            self._anchor_text.append(data)
        if self._paragraph is not None:
            self._paragraph.append(data)

    def handle_endtag(self, tag):
        if tag == "main":
            self._inside_main = False
            self._figure_depth = 0
        elif tag == "a" and self._href:
            self.links.append((self._href, " ".join("".join(self._anchor_text).split())))
            self._href = ""
        elif tag == "p" and self._paragraph is not None:
            self.paragraphs.append(" ".join("".join(self._paragraph).split()))
            self._paragraph = None
        elif tag == "figcaption" and self._caption is not None:
            caption = " ".join("".join(self._caption).split())
            if self.image_container == "main" and caption:
                for index in range(self._figure_start, len(self.figure_images)):
                    src, alt = self.figure_images[index]
                    self.figure_images[index] = (src, caption)
                self._figure_start = len(self.figure_images)
            self._caption = None
        elif tag == "figure" and self._figure_depth:
            self._figure_depth -= 1
        elif tag == "article" and self._article_depth:
            self._article_depth -= 1
            if not self._article_depth:
                self._figure_depth = 0
            self._paragraph = None


def _title_key(title: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", title.casefold()))


def read_public_article_images(
    title: str, source: str, url: str, *, published_at: datetime | None, timeout: float,
) -> tuple[tuple[str, str], ...]:
    """Return figure images from a public publisher page with a matching title."""
    try:
        if not _article_host(url):
            if (
                urlsplit(url).hostname != "news.google.com"
                or source.strip().casefold() not in {"la nación", "la nacion", "lanacion.com.ar"}
                or published_at is None
            ):
                return ()
            folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
            slug = "-".join(_title_key(folded))
            date = published_at.strftime("%d%m%Y")
            url = f"https://www.lanacion.com.ar/el-mundo/{slug}-nid{date}/"
        article = _ArticlePage()
        article.feed(_read_page(url, timeout))
    except (OSError, ValueError, LookupError):
        return ()
    page_title = re.sub(r"\s+[-|–]\s+la naci[oó]n\s*$", "", article.title, flags=re.I)
    if _title_key(page_title) != _title_key(title):
        return ()
    return _figure_previews(article, url, title)


def read_escapade_earth_images(
    headline: str, *, timeout: float,
) -> tuple[tuple[str, str], ...]:
    """Resolve the verified ESCAPADE headline to NASA's original Earth images."""
    if _title_key(headline) != _title_key(_ESCAPADE_HEADLINE):
        return ()
    try:
        article = _ArticlePage(image_container="main")
        article.feed(_read_page(_ESCAPADE_URL, timeout))
    except (OSError, ValueError, LookupError):
        return ()
    page_title = re.sub(r"\s+[-|–]\s+NASA(?: Science)?\s*$", "", article.title, flags=re.I)
    if _title_key(page_title) != _title_key(_ESCAPADE_TITLE):
        return ()
    return tuple(
        (url, caption)
        for url, caption in _figure_previews(article, _ESCAPADE_URL, "")
        if re.search(r"\b(?:visible.light|infrared)\b", caption, re.I)
        and re.search(r"\bearth\b", caption, re.I)
    )


def _figure_previews(
    article: _ArticlePage, url: str, title: str,
) -> tuple[tuple[str, str], ...]:
    images: dict[str, str] = {}
    for src, alt in article.figure_images:
        try:
            preview = urljoin(url, src)
            parsed = urlsplit(preview)
            if (
                parsed.scheme == "https" and parsed.hostname
                and parsed.username is None and parsed.password is None
                and parsed.port in {443, None}
            ):
                images.setdefault(preview, alt.strip() or title)
        except ValueError:
            continue
        if len(images) == 5:
            break
    return tuple(images.items())


def search_nasa_science(
    topic: str, *, timeout: float,
) -> tuple[tuple[str, str, str], ...]:
    """Find relevant excerpts using NASA Science's own search."""
    query = re.sub(r"^(?:c[oó]mo|qu[eé])\s+(?:va a ser|ser[aá]|es)\s+", "", topic, flags=re.I)
    query = re.sub(r"^(?:el|la|los|las)\s+", "", query, flags=re.I)
    translations = {
        "luna": "moon", "lunar": "lunar", "tierra": "earth",
        "júpiter": "jupiter", "satélites": "satellites", "satélite": "satellite",
        "misiones": "missions", "misión": "mission", "fotos": "images",
        "imágenes": "images", "telescopio": "telescope", "base": "base",
    }
    filler = {
        "a", "al", "cómo", "con", "cuál", "cuáles", "de", "del", "el", "en",
        "es", "hay", "la", "las", "los", "mandó", "mando", "nuevas", "nuevos",
        "para", "qué", "que", "se", "si", "sobre", "un", "una", "y",
    }
    query = re.sub(
        r"\bsat[ée]lites\s+(?:que\s+)?(?:mand[oó]|envi[oó]|lanz[oó])\b",
        "spacecraft sent", query, flags=re.I,
    )
    query = re.sub(r"\bbase\s+(?:en\s+la\s+luna|lunar)\b", "lunar base", query, flags=re.I)
    words = _title_key(query)
    query = " ".join(translations.get(word, word) for word in words if word not in filler)
    if not query:
        return ()
    search_url = "https://science.nasa.gov/wp-json/wp/v2/search?" + urlencode(
        {"search": query.replace("spacecraft sent", "spacecraft"), "per_page": 8}
    )
    try:
        results = json.loads(_read_page(search_url, timeout))
    except (OSError, ValueError, LookupError):
        return ()
    if not isinstance(results, list):
        return ()

    terms = set(_title_key(query))
    equivalents = {
        "moon": {"moon", "lunar"},
        "spacecraft": {"spacecraft", "probe", "probes", "mission", "missions"},
        "sent": {"sent", "launched", "flew", "orbited", "traveled", "travelled", "arrived", "entered"},
        "images": {"images", "image", "photos", "photo"},
    }

    def read_candidate(result: object) -> tuple[str, str, str] | None:
        if not isinstance(result, dict):
            return None
        url, title = result.get("url"), result.get("title")
        if not isinstance(url, str) or not isinstance(title, str):
            return None
        try:
            if _article_host(url) != "science.nasa.gov":
                return None
            page = _ArticlePage(image_container="main")
            page.feed(_read_page(url, timeout))
        except (OSError, ValueError, LookupError):
            return None
        if not page.title:
            return None
        for paragraph in (*page.paragraphs, page.description):
            sentences = re.split(r"(?<=[.!?])\s+", paragraph)
            for index, sentence in enumerate(sentences):
                if "sent" in terms and index:
                    sentence = sentences[index - 1] + " " + sentence
                words = sentence.split()
                sentence_terms = set(_title_key(sentence))
                if "lunar base" in query and not re.search(
                    r"\b(?:lunar base|moon base|base on the moon|base camp)\b",
                    sentence, re.I,
                ):
                    continue
                if len(words) >= 8 and all(
                    sentence_terms & equivalents.get(term, {term}) for term in terms
                ):
                    excerpt = " ".join(words[:25]) + ("…" if len(words) > 25 else "")
                    return unescape(title), url, excerpt
        return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        found = executor.map(read_candidate, results[:8])
        return tuple(result for result in found if result is not None)[:3]


def read_public_article(
    title: str, source: str, url: str, *, timeout: float, focus: str = "",
    excluded: frozenset[str] = frozenset(),
) -> tuple[str, tuple[str, ...]] | None:
    """Read identifiable public article text from a supported publisher."""
    try:
        if not _article_host(url):
            if source.strip().casefold() != "chequeado":
                return None
            # Resolve a Google News wrapper through the publisher's public search.
            query = " ".join(word for word in _title_key(title) if len(word) >= 5)
            search_url = "https://chequeado.com/?" + urlencode({"s": query})
            candidates = _ArticlePage()
            candidates.feed(_read_page(search_url, timeout))
            url = next(
                (
                    urljoin(search_url, href)
                    for href, label in candidates.links
                    if _title_key(label) == _title_key(title)
                    and _article_host(urljoin(search_url, href)) == "chequeado.com"
                ),
                "",
            )
        if not url:
            return None
        article = _ArticlePage()
        article.feed(_read_page(url, timeout))
    except (OSError, ValueError, LookupError):
        return None
    page_title = article.title.removesuffix(f" - {source}").removesuffix(f" | {source}")
    if _title_key(page_title) != _title_key(title):
        return None
    sentences = (
        sentence
        for paragraph in (*article.paragraphs, article.description)
        for sentence in re.split(r"(?<=[.!?])\s+", paragraph)
        if len(sentence.split()) >= 8 and not re.search(r"https?://", sentence)
    )
    excerpts = []
    remaining_words = 25
    target = _focus_terms(focus or title)
    ranked = sorted(
        (sentence for sentence in dict.fromkeys(sentences) if sentence not in excluded),
        key=lambda sentence: sum(
            5 if term in _DETAIL_TERMS else 1
            for term in target.intersection(_focus_terms(sentence))
        ),
        reverse=True,
    )
    for sentence in ranked:
        if not target.intersection(_focus_terms(sentence)):
            continue
        words = sentence.split()
        if len(words) <= remaining_words:
            excerpts.append(sentence)
            remaining_words -= len(words)
        elif not excerpts and target.intersection(_focus_terms(sentence)):
            excerpt = " ".join(words[:remaining_words]) + "…"
            if excerpt not in excluded:
                excerpts.append(excerpt)
                break
        if len(excerpts) == 2 or remaining_words < 8:
            break
    if not excerpts and article.description:
        words = article.description.split()
        excerpt = " ".join(words[:25]) + ("…" if len(words) > 25 else "")
        if (
            len(words) >= 8 and not re.search(r"https?://", article.description)
            and excerpt not in excluded and target.intersection(_focus_terms(excerpt))
        ):
            excerpts.append(excerpt)
    return (url, tuple(excerpts)) if excerpts else None


_DETAIL_TERMS = frozenset({"prohib",  "regula", "descub", "hallaz", "efecto"})


def _focus_terms(text: str) -> set[str]:
    plain = "".join(
        char for char in unicodedata.normalize("NFD", text)
        if not unicodedata.combining(char)
    )
    return {
        word[:6]
        for word in _title_key(plain)
        if len(word) >= 5 and word not in {"nuevas", "nuevos", "sobre", "regiran", "desde"}
    }
