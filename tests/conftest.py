import io
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture
def sample_zip(tmp_path):
    """Archiv mit allem, was beim Neuschreiben erhalten bleiben muss."""
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        z.writestr("app.properties", "greeting=hallo\n")
    path = tmp_path / "sample.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.comment = b"Archivkommentar"
        z.writestr(zipfile.ZipInfo("mimetype", (2020, 1, 1, 0, 0, 0)), "application/epub+zip",
                   compress_type=zipfile.ZIP_STORED)
        z.writestr("README.md", "# Titel\r\nZeile zwei\r\n")
        zi = zipfile.ZipInfo("src/Main.java", (2021, 5, 5, 12, 0, 0))
        zi.comment = b"Eintragskommentar"
        zi.external_attr = 0o100755 << 16
        z.writestr(zi, "class Main {}\n", compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("docs/latin.txt", "Grüße aus Köln\n".encode("cp1252"))
        z.writestr("lib/inner.jar", inner.getvalue())
        z.writestr("bin/blob.bin", bytes(range(256)))
        z.writestr(zipfile.ZipInfo("empty/"), b"")
    return path


@pytest.fixture
def two_versions(tmp_path):
    """Zwei Fassungen eines Archivs: v1 und v2 mit typischen Unterschieden."""
    from java_classes import CLASSES

    def jar(classes, stamp):
        bio = io.BytesIO()
        with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in classes.items():
                z.writestr(zipfile.ZipInfo(name, stamp), data)
        return bio.getvalue()

    demo = CLASSES["com/example/Demo.class"]
    shape = CLASSES["com/example/Demo$Shape.class"]
    v1, v2 = tmp_path / "app-1.0.zip", tmp_path / "app-1.1.zip"
    with zipfile.ZipFile(v1, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("config/app.yml", "port: 8080\nname: app\n")
        z.writestr("README.md", "Version 1.0\n")
        z.writestr("alt.txt", "weg damit\n")
        z.writestr("lib/core.jar", jar({"com/example/Demo.class": demo}, (2020, 1, 1, 0, 0, 0)))
        z.writestr("lib/util.jar", jar({"com/example/Demo$Shape.class": shape},
                                       (2020, 1, 1, 0, 0, 0)))
        z.writestr("bild.bin", bytes(100))
    with zipfile.ZipFile(v2, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("config/app.yml", "port: 9090\nname: app\n")
        z.writestr("README.md", "Version 1.0\n")
        z.writestr("neu.txt", "hallo\n")
        z.writestr("lib/core.jar", jar({"com/example/Demo.class": shape}, (2021, 1, 1, 0, 0, 0)))
        z.writestr("lib/util.jar", jar({"com/example/Demo$Shape.class": shape},
                                       (2022, 6, 1, 0, 0, 0)))
        z.writestr("bild.bin", bytes(99) + b"x")
    return v1, v2


def corrupt_entry(data: bytes, name: str) -> bytes:
    """Kippt ein Byte im Inhalt eines (gespeicherten) Eintrags, so dass die CRC nicht passt."""
    import struct
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = z.getinfo(name)
    raw = bytearray(data)
    off = info.header_offset
    name_len, extra_len = struct.unpack("<HH", raw[off + 26:off + 30])
    raw[off + 30 + name_len + extra_len] ^= 0xFF
    return bytes(raw)


@pytest.fixture
def damaged_zip(tmp_path):
    import warnings
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_STORED) as z:
        z.writestr("ok.txt", "gut")
        z.writestr("kaputt.txt", "dieser Inhalt wird beschädigt")
    inner_bad = corrupt_entry(inner.getvalue(), "kaputt.txt")
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w", zipfile.ZIP_STORED) as z, warnings.catch_warnings():
        warnings.simplefilter("ignore")                          # doppelter Name ist Absicht
        z.writestr("README.md", "alles gut")
        z.writestr("daten.bin", bytes(range(200)))
        z.writestr("lib/inner.jar", inner_bad)
        z.writestr("../ausbruch.txt", "böse")
        z.writestr("doppelt.txt", "eins")
        z.writestr("doppelt.txt", "zwei")
    path = tmp_path / "beschaedigt.zip"
    path.write_bytes(corrupt_entry(outer.getvalue(), "daten.bin"))
    return path
