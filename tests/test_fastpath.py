from app.core import fastpath as fp
from app.fluxer.models import Message
from tests.conftest import load


def msg(content: str, **kw) -> Message:
    d = {"id": "1300000000000000099", "channel_id": "2", "guild_id": "1", "author": {"id": "9", "username": "x"},
         "content": content, "timestamp": "2026-11-28T18:00:00+00:00"}
    d.update(kw)
    return Message.from_dict(d)


def test_announcement_everyone():
    m = Message.from_dict(load("announcement_everyone.json"))
    r = fp.analyze(m)
    assert {"everyone", "filehost", "version", "keyword"} <= r.triggers
    assert r.urls == ["https://gofile.io/d/AbCd12", "https://mega.nz/file/xyz#key",
                      "https://whiplash.example.com/changelog/0.4.2"]  # trailing '.' and <> stripped
    assert set(r.file_urls) == {"https://gofile.io/d/AbCd12", "https://mega.nz/file/xyz#key"}
    assert "v0.4.2" in r.versions
    assert "out now" in r.keywords
    assert r.guess_category(m.full_text) == "RELEASE"


def test_hashes_with_filenames():
    m = Message.from_dict(load("hashes_post.json"))
    hs = fp.extract_hashes(m.content)
    by_algo = {h.algo: h for h in hs[:2]}
    assert by_algo["SHA256"].value == "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    assert by_algo["SHA256"].filename == "Whiplash_v0.4.2.zip"   # filename on the previous line
    assert by_algo["MD5"].filename == "Whiplash_v0.4.2.zip"
    launcher = [h for h in hs if h.value.startswith("3a7bd3")][0]
    assert launcher.filename == "Whiplash_Launcher_1.2.exe"      # sha256sum format: "<hash>  <file>"
    assert len(hs) == 3


def test_hash_lengths_and_no_false_positives():
    text = ("sha1 da39a3ee5e6b4b0d3255bfef95601890afd80709\n"
            "sha512 " + "ab" * 64 + "\n"
            "snowflake 12345678901234567890123456789012\n"   # 32 decimal digits: not a hash
            "too long " + "a" * 70 + "\n"
            "in url https://x.com/" + "c" * 64)
    hs = fp.extract_hashes(text)
    assert [h.algo for h in hs] == ["SHA1", "SHA512"]


def test_version_regex():
    assert fp.extract_versions("Build #1234 and v1.2.3.4, ver. 2.0, version 3") == \
           ["Build #1234", "v1.2.3.4", "ver. 2.0", "version 3"]
    assert fp.extract_versions("I have 2 builds and a v-neck") == []
    assert fp.extract_versions("see https://site.com/v2.5/download") == []  # never from URLs


def test_file_links_and_attachments():
    m = Message.from_dict(load("attachment_post.json"))
    r = fp.analyze(m)
    assert "file" in r.triggers
    assert r.files == ["Whiplash_v0.4.2.zip"]
    assert "hotfix" in r.keywords
    r2 = fp.analyze(msg("grab it https://cdn.example.org/builds/game-1.0.7z and https://github.com/a/b/releases/tag/v1"))
    assert r2.triggers >= {"file", "filehost"}
    assert r2.files == ["game-1.0.7z"]


def test_fluxer_attachments_count_by_file_type_only():
    def att(name):
        return {"id": name, "filename": name, "url": f"https://fluxerusercontent.com/attachments/1/2/{name}?ex=1"}
    for name in ("image.png", "3ngy0nypsu3i1.gif", "message.txt", "frame_00400_plane0_raw.png"):
        assert fp.analyze(msg("W GOONERS", attachments=[att(name)])).triggers == set(), name
    assert fp.analyze(msg("menu", attachments=[att("Z-ROX_Mod_Menu.zip")])).triggers == {"file"}
    assert fp.analyze(msg("https://fluxerusercontent.com/attachments/1/2/tool.dll?ex=1")).triggers == {"file"}
    r = fp.analyze(msg("magnet:?xt=urn:btih:a46e75b9feff01bbf4cd6542c279d514f533cb4a&dn=Whiplash"))
    assert r.triggers == {"magnet"} and r.guess_category("x") == "RELEASE"


def test_junk_from_general_not_triggered_except_keyword():
    m = Message.from_dict(load("general_junk.json"))
    r = fp.analyze(m)
    assert r.triggers == {"keyword"}  # "build" keyword - but #general is mode=off anyway
    r2 = fp.analyze(msg("lol nice meme https://tenor.com/view/x"))
    assert not r2.triggered


def test_guild_keywords_and_cyrillic():
    r = fp.analyze(msg("Сегодня СЛИВ нового трейлера"))
    assert "слив" in r.keywords and r.guess_category("Сегодня СЛИВ") == "LEAK"
    r2 = fp.analyze(msg("the Nightly is up"), ["nightly"])
    assert r2.keywords == ["nightly"]
    assert not fp.analyze(msg("rebuilding stuff")).keywords  # whole words only


def test_here_mention_and_embed():
    r = fp.analyze(msg("@here heads up"))
    assert "everyone" in r.triggers
    m = msg("", embeds=[{"type": "rich", "title": "Launcher 2.0", "description": "New launcher released",
                         "url": "https://whiplash.example.com/launcher"}])
    r2 = fp.analyze(m)
    assert "https://whiplash.example.com/launcher" in r2.urls
    assert r2.guess_category(m.full_text) == "LAUNCHER"


def test_normalize_url():
    n = fp.normalize_url
    assert n("http://WWW.Example.com/a/?utm_source=x&b=2&a=1#frag") == "https://example.com/a?a=1&b=2"
    assert n("https://example.com/a/") == n("https://example.com/a")
    a = "https://fluxerusercontent.com/attachments/1/2/f.zip?ex=1&sig=AAA"
    b = "https://fluxerusercontent.com/attachments/1/2/f.zip?ex=2&sig=BBB"
    assert n(a) == n(b)  # signed CDN query ignored
    assert fp.links_hash(["https://a.com/x", "https://b.com"]) == fp.links_hash(["https://b.com/", "https://a.com/x"])


def test_domain_matching():
    assert fp.domain_matches("cdn.github.com", {"github.com"})
    assert not fp.domain_matches("evilgithub.com", {"github.com"})
