"""Fast path: regex-only analysis of a message. No LLM, no I/O.

Hashes, URLs and version numbers are extracted here and are NEVER sent through the LLM.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.fluxer.models import Message

HASH_RE = re.compile(r"\b[a-fA-F0-9]{32}\b|\b[a-fA-F0-9]{40}\b|\b[a-fA-F0-9]{64}\b|\b[a-fA-F0-9]{128}\b")
URL_RE = re.compile(r"https?://[^\s<>()]+")
VERSION_RE = re.compile(r"\b(?:v|ver\.?|version|build\s*#?)\s*\d+(?:\.\d+){0,3}\b", re.IGNORECASE)
EVERYONE_RE = re.compile(r"@(?:everyone|here)\b")
MAGNET_RE = re.compile(r"magnet:\?xt=urn:[a-z0-9]+:[a-z0-9]{20,}", re.IGNORECASE)

HASH_ALGOS = {32: "MD5", 40: "SHA1", 64: "SHA256", 128: "SHA512"}

FILE_EXTS = (
    "zip", "7z", "rar", "exe", "msi", "apk", "iso", "pak", "tar", "gz", "tgz", "xz", "bz2", "zst",
    "dmg", "pkg", "appimage", "deb", "rpm", "jar", "ipa", "obb", "bin", "cab", "torrent", "xapk",
    "dll", "asi", "rpf",
)
FILENAME_RE = re.compile(r"[\w\-.()\[\]+]+\.(?:" + "|".join(FILE_EXTS) + r")\b", re.IGNORECASE)

FILEHOST_DOMAINS = {
    "mega.nz", "mega.io", "gofile.io", "pixeldrain.com", "mediafire.com", "drive.google.com",
    "docs.google.com", "dropbox.com", "dl.dropboxusercontent.com", "1drv.ms", "onedrive.live.com",
    "workupload.com", "catbox.moe", "files.catbox.moe", "krakenfiles.com", "buzzheavier.com", "qiwi.gg",
    "send.cm", "transfer.sh", "wetransfer.com", "we.tl", "terabox.com", "uploadnow.io", "files.fm",
    "objects.githubusercontent.com", "release-assets.githubusercontent.com",
}
# Fluxer's own attachment CDN is NOT a file host: screenshots, gifs and message.txt live there too.
# An attachment counts only by its file type (FILE_EXTS -> trigger "file").
# Hosts whose URLs carry volatile signatures in the query string: dedup ignores the query.
SIGNED_QUERY_DOMAINS = {"fluxerusercontent.com", "media.fluxer.app", "cdn.fluxer.app", "uploads.fluxer.app",
                        "objects.githubusercontent.com", "release-assets.githubusercontent.com"}

GLOBAL_KEYWORDS = (
    "download", "release", "released", "build", "launcher", "patch", "hotfix", "out now",
    "leak", "leaked", "слив", "релиз", "билд",
)

_TRAILING = ".,;:!?'\"*_~|>]}"
_TRACKING_PARAMS = re.compile(r"^(utm_\w+|fbclid|gclid|ref|ref_src|si)$", re.IGNORECASE)


@dataclass
class HashInfo:
    algo: str
    value: str
    filename: str | None = None

    def as_dict(self) -> dict:
        return {"algo": self.algo, "value": self.value, "filename": self.filename}


@dataclass
class FastResult:
    triggers: set[str] = field(default_factory=set)   # file | filehost | magnet | version | keyword | everyone
    urls: list[str] = field(default_factory=list)      # all URLs, original form, ordered
    file_urls: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)      # filenames seen (attachments, URL basenames, text)
    hashes: list[HashInfo] = field(default_factory=list)
    versions: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    everyone: bool = False

    @property
    def triggered(self) -> bool:
        return bool(self.triggers)

    def guess_category(self, text: str) -> str:
        """Rough category for the instant headline; the LLM summary may correct it a few seconds later."""
        low = text.lower()
        kws = set(self.keywords)
        if kws & {"leak", "leaked", "слив"} or re.search(r"(?<!\w)(leaks?|утечк\w*|слив\w*)(?!\w)", low):
            return "LEAK"
        if self.triggers & {"file", "filehost", "magnet", "version"}:
            return "RELEASE"
        if "launcher" in low or "лаунчер" in low:
            return "LAUNCHER"
        if kws & {"release", "released", "build", "patch", "hotfix", "download", "out now", "релиз", "билд"}:
            return "RELEASE"
        return "IMPORTANT"


# ---------------------------------------------------------------- URL helpers
def extract_urls(text: str) -> list[str]:
    out: list[str] = []
    for m in URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(_TRAILING)
        # Markdown link [label](url) is cut by "(" in the regex; a trailing ")" is not part of the URL.
        if url and url not in out:
            out.append(url)
    return out


def domain_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def domain_matches(host: str, domains: Iterable[str]) -> bool:
    """`sub.example.com` matches `example.com`."""
    host = host.lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    path = parts.path.rstrip("/") or ""
    if domain_matches(host, SIGNED_QUERY_DOMAINS):
        query = ""
    else:
        q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING_PARAMS.match(k)]
        query = urlencode(sorted(q))
    return urlunsplit(("https", host, path, query, ""))


def links_hash(urls: Iterable[str]) -> str:
    norm = sorted({normalize_url(u) for u in urls})
    return hashlib.sha1("\n".join(norm).encode()).hexdigest()


def is_file_url(url: str) -> bool:
    parts = urlsplit(url)
    path = parts.path.lower()
    if any(path.endswith("." + ext) for ext in FILE_EXTS):
        return True
    return False


def is_filehost_url(url: str) -> bool:
    host = domain_of(url)
    if domain_matches(host, FILEHOST_DOMAINS):
        return True
    if host == "github.com" and "/releases" in urlsplit(url).path:
        return True
    return False


def url_basename(url: str) -> str | None:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    return name if FILENAME_RE.fullmatch(name or "") else None


# ---------------------------------------------------------------- hashes / versions
def _strip_urls(text: str) -> str:
    return URL_RE.sub(" ", text or "")


def extract_hashes(text: str) -> list[HashInfo]:
    """Hex digests by length (MD5/SHA1/SHA256/SHA512), with the filename on the same/previous line if any."""
    out: list[HashInfo] = []
    seen: set[str] = set()
    prev_file: str | None = None
    for line in _strip_urls(text).splitlines():
        if not line.strip():
            prev_file = None  # a blank line ends a "filename + its hashes" group
            continue
        files_here = FILENAME_RE.findall(line)
        found_any = False
        for m in HASH_RE.finditer(line):
            value = m.group(0)
            if value.isdigit():  # pure-decimal runs are snowflakes / numbers, not digests
                continue
            low = value.lower()
            if low in seen:
                continue
            seen.add(low)
            found_any = True
            filename = files_here[0] if files_here else prev_file
            out.append(HashInfo(HASH_ALGOS[len(value)], value, filename))
        if files_here and not found_any:
            prev_file = files_here[-1]
    return out


def extract_versions(text: str) -> list[str]:
    out: list[str] = []
    for m in VERSION_RE.finditer(_strip_urls(text)):
        v = re.sub(r"\s+", " ", m.group(0)).strip()
        if v.lower() not in (x.lower() for x in out):
            out.append(v)
    return out


def find_keywords(text: str, keywords: Iterable[str]) -> list[str]:
    low = (text or "").lower()
    hits = []
    for kw in keywords:
        kw = kw.strip().lower()
        if not kw:
            continue
        if re.search(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", low):
            hits.append(kw)
    return hits


def mentions_everyone(msg: Message) -> bool:
    return msg.mention_everyone or msg.mention_here or bool(EVERYONE_RE.search(msg.content or ""))


# ---------------------------------------------------------------- main entry
def analyze(msg: Message, guild_keywords: Iterable[str] = ()) -> FastResult:
    text = msg.full_text
    res = FastResult()

    urls = extract_urls(text)
    for u in msg.embed_urls:
        if u not in urls:
            urls.append(u)
    for a in msg.attachments:
        if a.url and a.url not in urls:
            urls.append(a.url)
    res.urls = urls

    for a in msg.attachments:
        if a.filename and FILENAME_RE.fullmatch(a.filename):
            res.files.append(a.filename)
            res.triggers.add("file")
            if a.url:
                res.file_urls.append(a.url)

    for u in urls:
        if u in res.file_urls:
            continue
        if is_file_url(u):
            res.triggers.add("file")
            res.file_urls.append(u)
            if (b := url_basename(u)) and b not in res.files:
                res.files.append(b)
        elif is_filehost_url(u):
            res.triggers.add("filehost")
            res.file_urls.append(u)

    if MAGNET_RE.search(text):
        res.triggers.add("magnet")

    for name in FILENAME_RE.findall(_strip_urls(text)):
        if name not in res.files:
            res.files.append(name)

    res.hashes = extract_hashes(text)
    res.versions = extract_versions(text)
    if res.versions:
        res.triggers.add("version")

    res.keywords = find_keywords(text, {*GLOBAL_KEYWORDS, *guild_keywords})
    if res.keywords:
        res.triggers.add("keyword")

    res.everyone = mentions_everyone(msg)
    if res.everyone:
        res.triggers.add("everyone")
    return res
