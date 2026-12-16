#!/usr/bin/env python3
"""zipnav – eine TUI, um ZIP-Archive wie Ordner zu durchsuchen und Textdateien darin zu bearbeiten.

Aufruf:
    zipnav ARCHIV.zip [PFAD[:ZEILE]] [--backup]
    zipnav ARCHIV.zip/PFAD[:ZEILE]

Verschachtelte Archive (.jar, .war, .zip in .zip, .docx, …) öffnet man mit Enter wie einen Ordner.
Dateien und Ordner lassen sich von der Platte importieren (i oder per Drag & Drop ins Terminal),
Einträge durch Dateien von der Platte ersetzen (R) und auf die Platte exportieren (x).
Mit Strg+S wird das ganze Archiv neu geschrieben, auch die verschachtelten Archive, die sich
geändert haben. Das Speichern läuft über eine temporäre Datei, die geprüft und dann atomar
eingesetzt wird. Reihenfolge, Kompressionsart, Rechte, Zeitstempel und Kommentare der Einträge
bleiben erhalten.
"""
from __future__ import annotations

import argparse
import codecs
import copy
import dataclasses
import difflib
import io
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterator

try:
    from rich.text import Text
    from textual import events, on
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.coordinate import Coordinate
    from textual.screen import ModalScreen
    from textual.suggester import Suggester
    from textual.widgets import (Button, Checkbox, ContentSwitcher, DataTable, DirectoryTree,
                                 Footer, Header, Input, Label, OptionList, ProgressBar, Static,
                                 TextArea)
    from textual.widgets.option_list import Option
    from textual.widgets.text_area import Selection
    from textual.worker import get_current_worker
except ImportError:  # pragma: no cover
    sys.exit("zipnav braucht das Paket 'textual':  pip install 'textual[syntax]'")

MAX_EDIT_SIZE = 8 * 1024 * 1024          # größere Dateien nur über den externen Editor
ZIP64_EXTRA = 0x0001
TIME_EXTRAS = {0x5455, 0x000A}            # Unix- bzw. NTFS-Zeitstempel
SUPPORTED_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED,
                         zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
if hasattr(zipfile, "ZIP_ZSTANDARD"):     # Python ≥ 3.14
    SUPPORTED_COMPRESSION.add(zipfile.ZIP_ZSTANDARD)
COMPRESSION_NAMES = {0: "gespeichert", 8: "Deflate", 12: "BZIP2", 14: "LZMA", 93: "Zstandard"}
ARCHIVE_EXTS = {".zip", ".jar", ".war", ".ear", ".aar", ".apk", ".epub", ".docx", ".xlsx",
                ".pptx", ".odt", ".ods", ".odp", ".whl", ".nupkg", ".vsix", ".xpi", ".cbz", ".kmz"}
LANGUAGES = {
    ".py": "python", ".json": "json", ".md": "markdown", ".markdown": "markdown",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".html": "html", ".htm": "html",
    ".css": "css", ".js": "javascript", ".mjs": "javascript", ".java": "java", ".rs": "rust",
    ".go": "go", ".sql": "sql", ".sh": "bash", ".bash": "bash", ".xml": "xml", ".pom": "xml",
    ".xsd": "xml", ".xsl": "xml", ".svg": "xml", ".fxml": "xml", ".xhtml": "xml",
}


# --------------------------------------------------------------------------------------------
# Archiv-Modell
# --------------------------------------------------------------------------------------------

class ArchiveError(Exception):
    pass


class SaveCancelled(ArchiveError):
    pass


Progress = Callable[[str, int, int, str], None]     # (Phase, erledigt, gesamt, Eintrag)


def strip_extra(extra: bytes, ids: set[int]) -> bytes:
    """Entfernt Extra-Felder mit den angegebenen Header-IDs."""
    out, i = bytearray(), 0
    while i + 4 <= len(extra):
        hid, size = struct.unpack("<HH", extra[i:i + 4])
        end = i + 4 + size
        if end > len(extra):
            break                          # kaputter Rest: verwerfen
        if hid not in ids:
            out += extra[i:end]
        i = end
    return bytes(out)


def clone_info(src: zipfile.ZipInfo, name: str) -> zipfile.ZipInfo:
    dt = src.date_time if src.date_time[0] >= 1980 else (1980, 1, 1, 0, 0, 0)
    zi = zipfile.ZipInfo(name, dt)
    zi.compress_type = src.compress_type if src.compress_type in SUPPORTED_COMPRESSION \
        else zipfile.ZIP_DEFLATED
    zi.comment = src.comment
    zi.extra = strip_extra(src.extra, {ZIP64_EXTRA})   # zipfile schreibt Zip64 selbst
    zi.create_system = src.create_system
    zi.external_attr = src.external_attr
    zi.internal_attr = src.internal_attr
    return zi


def touch(info: zipfile.ZipInfo) -> None:
    info.date_time = time.localtime()[:6]
    info.extra = strip_extra(info.extra, TIME_EXTRAS | {ZIP64_EXTRA})


@dataclass
class Entry:
    info: zipfile.ZipInfo                  # Metadaten, mit denen geschrieben wird
    src: zipfile.ZipInfo | None            # Originaleintrag in der Quelle (None = neu)
    data: bytes | None = None              # geänderter Inhalt
    child: "Archive | None" = None         # geöffnetes verschachteltes Archiv
    dirty: bool = False
    base_name: str | None = None           # Name beim Öffnen/letzten Speichern (None = neu)
    base_data: bytes | None = None         # Inhalt beim letzten Speichern (None = aus src lesen)
    base_compress: int | None = None       # Kompression beim Öffnen/letzten Speichern

    @property
    def is_dir(self) -> bool:
        return self.info.filename.endswith("/")

    @property
    def size(self) -> int:
        if self.data is not None:
            return len(self.data)
        return self.src.file_size if self.src is not None else 0


class Archive:
    def __init__(self, zf: zipfile.ZipFile | None, label: str):
        self.zf = zf
        self.label = label
        self.entries: dict[str, Entry] = {}
        self.comment = b""
        self.structure_dirty = False
        self.read_only_reason: str | None = None
        self.base_names: set[str] = set()      # Einträge beim Öffnen/letzten Speichern
        self.base_comment = b""
        if zf is None:
            return
        self.comment = self.base_comment = zf.comment
        infos = zf.infolist()
        names = [i.filename for i in infos]
        if len(set(names)) != len(names):
            self.read_only_reason = "enthält doppelte Einträge"
        elif any(i.flag_bits & 0x1 for i in infos):
            self.read_only_reason = "enthält verschlüsselte Einträge"
        elif any(i.compress_type not in SUPPORTED_COMPRESSION for i in infos):
            self.read_only_reason = "nutzt eine nicht unterstützte Kompression"
        for i in infos:
            self.entries[i.filename] = Entry(info=clone_info(i, i.filename), src=i,
                                             base_name=i.filename, base_compress=i.compress_type)
        self.base_names = set(names)

    @classmethod
    def open_path(cls, path: str) -> "Archive":
        label = os.path.basename(path)
        if not os.path.exists(path):
            return cls(None, label)
        return cls(zipfile.ZipFile(path), label)

    @classmethod
    def from_bytes(cls, data: bytes, label: str) -> "Archive":
        return cls(zipfile.ZipFile(io.BytesIO(data)), label)

    # --- Zustand ------------------------------------------------------------------------
    @property
    def read_only(self) -> bool:
        return self.read_only_reason is not None

    @property
    def dirty(self) -> bool:
        return self.structure_dirty or self.comment != self.base_comment or any(
            e.dirty or (e.child is not None and e.child.dirty) for e in self.entries.values())

    def mark_clean(self) -> None:
        """Der aktuelle Stand wird zum neuen Ausgangsstand (nach dem Speichern)."""
        self.structure_dirty = False
        self.base_names = set(self.entries)
        self.base_comment = self.comment
        for name, e in self.entries.items():
            e.dirty = False
            e.base_name = name
            e.base_compress = e.info.compress_type
            if e.data is not None:
                e.base_data = e.data
            if e.child is not None:
                e.child.mark_clean()

    def base_bytes(self, e: Entry) -> bytes | None:
        """Inhalt eines Eintrags im Ausgangsstand."""
        if e.base_data is not None:
            return e.base_data
        if e.src is not None and not e.is_dir:
            return self.zf.read(e.src)
        return None

    def _check_writable(self) -> None:
        if self.read_only:
            raise ArchiveError(f"„{self.label}“ ist schreibgeschützt: {self.read_only_reason}")

    # --- Lesen --------------------------------------------------------------------------
    def read(self, name: str) -> bytes:
        e = self.entries[name]
        if e.child is not None and e.child.dirty:
            return e.child.to_bytes()
        if e.data is not None:
            return e.data
        if e.src is None or e.is_dir:
            return b""
        return self.zf.read(e.src)

    def head(self, name: str, n: int) -> bytes:
        e = self.entries[name]
        if e.child is not None:
            return b"PK\x03\x04"
        if e.data is not None:
            return e.data[:n]
        if e.src is None or e.is_dir:
            return b""
        with self.zf.open(e.src) as f:
            return f.read(n)

    def path_exists(self, path: str) -> bool:
        p = path.rstrip("/")
        return p in self.entries or any(n.startswith(p + "/") for n in self.entries)

    def count_under(self, prefix: str) -> int:
        return sum(1 for n in self.entries if n.startswith(prefix) and n != prefix)

    def listdir(self, prefix: str):
        """Liefert (ordner→Entry|None, geänderte Ordner, [(name, Entry)]) direkt unter prefix."""
        dirs: dict[str, Entry | None] = {}
        dirty_dirs: set[str] = set()
        files: list[tuple[str, Entry]] = []
        for name, e in self.entries.items():
            if not name.startswith(prefix) or name == prefix:
                continue
            head, sep, tail = name[len(prefix):].partition("/")
            if sep:
                d = prefix + head + "/"
                if tail == "":
                    dirs[d] = e
                else:
                    dirs.setdefault(d, None)
                if e.dirty or (e.child is not None and e.child.dirty):
                    dirty_dirs.add(d)
            else:
                files.append((name, e))
        return dirs, dirty_dirs, files

    # --- Ändern -------------------------------------------------------------------------
    def set_data(self, name: str, data: bytes) -> None:
        self._check_writable()
        e = self.entries[name]
        e.data, e.child, e.dirty = data, None, True
        touch(e.info)

    def comment_text(self, data: bytes | None = None) -> str:
        data = self.comment if data is None else data
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("cp437")          # Vorgabe des ZIP-Formats ohne UTF-8

    def set_comment(self, text: str) -> None:
        self._check_writable()
        data = text.encode("utf-8")
        if len(data) > 65535:
            raise ArchiveError("Der Kommentar ist zu lang (höchstens 65535 Bytes)")
        self.comment = data

    def set_compression(self, names: list[str], method: int) -> int:
        """Stellt die Kompression von Dateien (Ordner: alles darin) um. Liefert die Anzahl."""
        self._check_writable()
        if method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ArchiveError("Nur „gespeichert“ und „Deflate“ sind vorgesehen")
        targets = {n for key in names
                   for n in ([m for m in self.entries if m.startswith(key)] if key.endswith("/")
                             else [key])}
        changed = 0
        for n in targets:
            e = self.entries[n]
            if not e.is_dir and e.info.compress_type != method:
                e.info.compress_type = method
                e.dirty = True
                changed += 1
        return changed

    def add_file(self, path: str, data: bytes = b"", mode: int = 0o644,
                 mtime: float | None = None) -> None:
        self._check_writable()
        if self.path_exists(path):
            raise ArchiveError(f"„{path}“ existiert bereits")
        dt = time.localtime(mtime)[:6]
        zi = zipfile.ZipInfo(path, dt if dt[0] >= 1980 else (1980, 1, 1, 0, 0, 0))
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = (stat.S_IFREG | (mode & 0o7777)) << 16
        self.entries[path] = Entry(zi, None, data, dirty=True)
        self.structure_dirty = True

    def add_dir(self, path: str) -> None:
        self._check_writable()
        path = path.rstrip("/") + "/"
        if self.path_exists(path):
            raise ArchiveError(f"„{path}“ existiert bereits")
        zi = zipfile.ZipInfo(path, time.localtime()[:6])
        zi.external_attr = (0o40755 << 16) | 0x10
        self.entries[path] = Entry(zi, None, None, dirty=True)
        self.structure_dirty = True

    def _keep_parent(self, path: str) -> None:
        """Ein Ordner bleibt bestehen, auch wenn sein letzter Eintrag gelöscht/verschoben wird."""
        parent = path.rstrip("/").rpartition("/")[0]
        if parent and not any(n.startswith(parent + "/") for n in self.entries):
            self.add_dir(parent + "/")

    def delete(self, key: str) -> None:
        self._check_writable()
        victims = [n for n in self.entries if n.startswith(key)] if key.endswith("/") else [key]
        for n in victims:
            del self.entries[n]
        self.structure_dirty = True
        self._keep_parent(key)

    def rename(self, old: str, new: str) -> str:
        """Benennt Datei oder Ordner (old endet auf '/') um bzw. verschiebt sie. Liefert den neuen Schlüssel."""
        self._check_writable()
        if old.endswith("/"):
            new = new.rstrip("/") + "/"
            if new == old:
                return old
            if new.startswith(old):
                raise ArchiveError("Ein Ordner kann nicht in sich selbst verschoben werden")
            moved = {n: new + n[len(old):] for n in self.entries if n.startswith(old)}
        else:
            if new == old:
                return old
            moved = {old: new}
        if self.path_exists(new):
            raise ArchiveError(f"„{new}“ existiert bereits")
        entries: dict[str, Entry] = {}
        for n, e in self.entries.items():           # Reihenfolge bleibt erhalten
            nn = moved.get(n, n)
            if nn != n:
                e.info = clone_info(e.info, nn)
                e.dirty = True
            entries[nn] = e
        self.entries = entries
        self.structure_dirty = True
        self._keep_parent(old)
        return new

    # --- Schreiben ----------------------------------------------------------------------
    def write_to(self, f, progress: Progress | None = None,
                 cancelled: Callable[[], bool] = lambda: False) -> None:
        total = len(self.entries)
        with zipfile.ZipFile(f, "w", allowZip64=True) as out:
            out.comment = self.comment
            for done, (name, e) in enumerate(self.entries.items()):
                if cancelled():
                    raise SaveCancelled("Speichern abgebrochen")
                if progress:
                    progress("Schreibe", done, total, name)
                if e.child is not None and e.child.dirty:
                    e.data = e.child.to_bytes()
                    touch(e.info)
                zi = clone_info(e.info, name)
                out.writestr(zi, b"" if e.is_dir else self.read(name))

    def to_bytes(self) -> bytes:
        bio = io.BytesIO()
        self.write_to(bio)
        return bio.getvalue()

    def save(self, path: str, backup: bool = False, progress: Progress | None = None,
             cancelled: Callable[[], bool] = lambda: False) -> None:
        """Schreibt atomar: temporäre Datei, Prüfung aller CRCs, dann Austausch.

        Bricht cancelled() vorher ab, bleibt die Datei auf der Platte unverändert.
        """
        self._check_writable()
        path = os.path.realpath(path)
        fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp",
                                   dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "w+b") as f:
                self.write_to(f, progress, cancelled)
                f.flush()
                os.fsync(f.fileno())
                f.seek(0)
                with zipfile.ZipFile(f) as check:      # CRC aller Einträge prüfen
                    infos = check.infolist()
                    for done, info in enumerate(infos):
                        if cancelled():
                            raise SaveCancelled("Speichern abgebrochen")
                        if progress:
                            progress("Prüfe", done, len(infos), info.filename)
                        try:
                            with check.open(info) as member:
                                while member.read(1 << 20):
                                    pass
                        except Exception as ex:
                            raise ArchiveError(f"Prüfung des neuen Archivs fehlgeschlagen bei "
                                               f"„{info.filename}“: {ex}") from None
                    if progress:
                        progress("Prüfe", len(infos), len(infos), "")
            if os.path.exists(path):
                shutil.copymode(path, tmp)
                if backup:
                    shutil.copy2(path, path + ".bak")
            else:
                umask = os.umask(0)
                os.umask(umask)
                os.chmod(tmp, 0o666 & ~umask)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        self.mark_clean()


# --------------------------------------------------------------------------------------------
# Hilfsfunktionen
# --------------------------------------------------------------------------------------------

_BOMS = [(codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF32_LE, "utf-32-le"),
         (codecs.BOM_UTF32_BE, "utf-32-be"), (codecs.BOM_UTF16_LE, "utf-16-le"),
         (codecs.BOM_UTF16_BE, "utf-16-be")]


def decode_text(data: bytes) -> tuple[str, str, bytes] | None:
    """(text, encoding, bom) oder None, wenn die Daten nicht nach Text aussehen."""
    for bom, enc in _BOMS:
        if data.startswith(bom):
            try:
                return data[len(bom):].decode(enc), enc, bom
            except UnicodeDecodeError:
                return None
    sample = data[:8192]
    if b"\x00" in sample:
        return None
    try:
        return data.decode("utf-8"), "utf-8", b""
    except UnicodeDecodeError:
        pass
    ctrl = sum(1 for b in sample if b < 32 and b not in (9, 10, 12, 13, 27))
    if ctrl > len(sample) * 0.02:
        return None
    try:
        return data.decode("cp1252"), "cp1252", b""
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1", b""


# --- Java-Klassendateien -------------------------------------------------------------------

_PRIMS = {"B": "byte", "C": "char", "D": "double", "F": "float", "I": "int", "J": "long",
          "S": "short", "Z": "boolean", "V": "void"}
_CLASS_FLAGS = [(0x0001, "public"), (0x0010, "final"), (0x0400, "abstract")]
_FIELD_FLAGS = [(0x0001, "public"), (0x0002, "private"), (0x0004, "protected"), (0x0008, "static"),
                (0x0010, "final"), (0x0040, "volatile"), (0x0080, "transient")]
_METHOD_FLAGS = [(0x0001, "public"), (0x0002, "private"), (0x0004, "protected"),
                 (0x0008, "static"), (0x0010, "final"), (0x0020, "synchronized"),
                 (0x0100, "native"), (0x0400, "abstract"), (0x0800, "strictfp")]
ACC_INTERFACE, ACC_ANNOTATION, ACC_ENUM, ACC_MODULE = 0x0200, 0x2000, 0x4000, 0x8000
ACC_SYNTHETIC, ACC_BRIDGE, ACC_VARARGS = 0x1000, 0x0040, 0x0080


@dataclass
class Member:
    access: int
    name: str
    descriptor: str
    signature: str | None = None
    exceptions: list[str] = field(default_factory=list)


@dataclass
class ClassFile:
    major: int
    minor: int
    access: int
    name: str
    super_name: str | None
    interfaces: list[str]
    fields: list[Member]
    methods: list[Member]
    signature: str | None = None
    source: str | None = None


def looks_like_class(name: str, head: bytes) -> bool:
    if head[:4] != b"\xca\xfe\xba\xbe" or len(head) < 8:
        return False
    return name.lower().endswith(".class") or 45 <= int.from_bytes(head[6:8], "big") < 100


def parse_class(data: bytes) -> ClassFile:
    """Liest Kopf, Felder und Methoden einer .class-Datei (ohne Bytecode)."""
    pos = 0

    def take(fmt: str):
        nonlocal pos
        values = struct.unpack_from(">" + fmt, data, pos)
        pos += struct.calcsize(">" + fmt)
        return values[0] if len(values) == 1 else values

    def raw(n: int) -> bytes:
        nonlocal pos
        if pos + n > len(data):
            raise ValueError("Datei zu kurz")
        pos += n
        return data[pos - n:pos]

    if take("I") != 0xCAFEBABE:
        raise ValueError("keine Klassendatei")
    minor, major = take("HH")
    count = take("H")
    cp: list = [None] * count
    i = 1
    while i < count:
        tag = take("B")
        if tag == 1:
            cp[i] = raw(take("H")).decode("utf-8", "replace")
        elif tag in (7, 8, 16, 19, 20):
            cp[i] = ("ref", take("H"))
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            raw(4)
        elif tag in (5, 6):
            raw(8)
            i += 1
        elif tag == 15:
            raw(3)
        else:
            raise ValueError(f"unbekannter Konstantentyp {tag}")
        i += 1

    def utf(idx: int) -> str:
        value = cp[idx]
        if not isinstance(value, str):
            raise ValueError("ungültiger Konstantenverweis")
        return value

    def cls(idx: int) -> str | None:
        return utf(cp[idx][1]).replace("/", ".") if idx else None

    def attributes() -> dict[str, bytes]:
        return {utf(take("H")): raw(take("I")) for _ in range(take("H"))}

    def members() -> list[Member]:
        out = []
        for _ in range(take("H")):
            acc, name_idx, desc_idx = take("HHH")
            m = Member(acc, utf(name_idx), utf(desc_idx))
            attrs = attributes()
            if "Signature" in attrs:
                m.signature = utf(struct.unpack(">H", attrs["Signature"][:2])[0])
            if "Exceptions" in attrs:
                ex = attrs["Exceptions"]
                m.exceptions = [cls(struct.unpack_from(">H", ex, 2 + 2 * k)[0])
                                for k in range(struct.unpack(">H", ex[:2])[0])]
            out.append(m)
        return out

    access = take("H")
    name, super_name = cls(take("H")), cls(take("H"))
    interfaces = [cls(take("H")) for _ in range(take("H"))]
    fields, methods = members(), members()
    attrs = attributes()
    cf = ClassFile(major, minor, access, name, super_name, interfaces, fields, methods)
    if "Signature" in attrs:
        cf.signature = utf(struct.unpack(">H", attrs["Signature"][:2])[0])
    if "SourceFile" in attrs:
        cf.source = utf(struct.unpack(">H", attrs["SourceFile"][:2])[0])
    return cf


def short_type(name: str) -> str:
    """java.lang.String → String (nur direkt in java.lang)."""
    rest = name[len("java.lang."):]
    return rest if name.startswith("java.lang.") and "." not in rest else name


class _Sig:
    """Liest Deskriptoren und generische Signaturen (JVMS 4.7.9.1)."""

    def __init__(self, s: str):
        self.s, self.i = s, 0

    def peek(self) -> str:
        return self.s[self.i] if self.i < len(self.s) else ""

    def take(self, expected: str | None = None) -> str:
        ch = self.peek()
        if not ch or (expected and ch != expected):
            raise ValueError(f"Signatur: „{expected}“ erwartet in {self.s!r}")
        self.i += 1
        return ch

    def ident(self, stops: str) -> str:
        j = self.i
        while j < len(self.s) and self.s[j] not in stops:
            j += 1
        out, self.i = self.s[self.i:j], j
        return out

    def type_params(self) -> str:
        if self.peek() != "<":
            return ""
        self.take("<")
        params = []
        while self.peek() != ">":
            name, bounds = self.ident(":"), []
            while self.peek() == ":":
                self.take(":")
                if self.peek() not in (":", ">") and self.peek():
                    bounds.append(self.field_type())
            bounds = [b for b in bounds if b != "Object"]
            params.append(name + (" extends " + " & ".join(bounds) if bounds else ""))
        self.take(">")
        return "<" + ", ".join(params) + ">"

    def type(self) -> str:
        if self.peek() in _PRIMS:
            return _PRIMS[self.take()]
        return self.field_type()

    def field_type(self) -> str:
        c = self.take()
        if c == "L":
            return self.class_type()
        if c == "T":
            name = self.ident(";")
            self.take(";")
            return name
        if c == "[":
            return self.type() + "[]"
        raise ValueError(f"Signatur: unerwartet „{c}“ in {self.s!r}")

    def class_type(self) -> str:
        out = short_type(self.ident("<.;").replace("/", "."))
        while True:
            if self.peek() == "<":
                out += self.type_args()
            if self.take() == ";":
                return out
            out += "." + self.ident("<.;")

    def type_args(self) -> str:
        self.take("<")
        args = []
        while self.peek() != ">":
            c = self.peek()
            if c == "*":
                self.take()
                args.append("?")
            elif c in "+-":
                self.take()
                args.append(("? extends " if c == "+" else "? super ") + self.field_type())
            else:
                args.append(self.field_type())
        self.take(">")
        return "<" + ", ".join(args) + ">"

    def method(self) -> tuple[str, list[str], str, list[str]]:
        tparams = self.type_params()
        self.take("(")
        params = []
        while self.peek() != ")":
            params.append(self.type())
        self.take(")")
        ret = self.type()
        throws = []
        while self.peek() == "^":
            self.take()
            throws.append(self.field_type())
        return tparams, params, ret, throws


def java_version(major: int, minor: int) -> str:
    if major >= 49:
        v = f"Java {major - 44}"
    else:
        v = {45: "Java 1.0/1.1", 46: "Java 1.2", 47: "Java 1.3", 48: "Java 1.4"}.get(major, "?")
    if minor == 0xFFFF:
        v += " (mit Preview-Features)"
    return v


def _flags(access: int, table) -> list[str]:
    return [word for bit, word in table if access & bit]


def render_class(cf: ClassFile) -> Text:
    """Zusammenfassung wie „javap -p“, mit Generics."""
    simple = cf.name.rpartition(".")[2].rpartition("$")[2]
    flags = _flags(cf.access, _CLASS_FLAGS)
    if cf.access & ACC_ANNOTATION:
        kind = "@interface"
    elif cf.access & ACC_INTERFACE:
        kind = "interface"
    elif cf.access & ACC_ENUM:
        kind = "enum"
    elif cf.access & ACC_MODULE:
        kind = "module"
    elif cf.super_name == "java.lang.Record":
        kind = "record"
    else:
        kind = "class"
    if kind in ("interface", "@interface"):
        flags = [f for f in flags if f != "abstract"]
    if kind in ("enum", "record"):
        flags = [f for f in flags if f != "final"]
    tparams, sup, ifaces = "", cf.super_name, list(cf.interfaces)
    if cf.signature:
        try:
            sig = _Sig(cf.signature)
            tparams = sig.type_params()
            sup = sig.field_type()
            ifaces = []
            while sig.peek():
                ifaces.append(sig.field_type())
        except (ValueError, IndexError):
            pass
    sup = short_type(sup) if sup and "<" not in sup else sup
    ifaces = [short_type(i) if "<" not in i else i for i in ifaces]
    head = " ".join(flags + [kind, cf.name + tparams])
    if kind == "class" and sup and sup != "Object":
        head += " extends " + sup
    if kind == "@interface":
        ifaces = [i for i in ifaces if i != "java.lang.annotation.Annotation"]
    if ifaces:
        head += (" extends " if kind in ("interface", "@interface") else " implements ") + \
            ", ".join(ifaces)

    t = Text()
    t.append(head + "\n", style="bold")
    info = f"{java_version(cf.major, cf.minor)} · Klassenformat {cf.major}.{cf.minor}"
    if cf.source:
        info += f" · Quelle: {cf.source}"
    t.append(info + "\n", style="dim")

    def member_type(m: Member, method: bool):
        for text in (m.signature, m.descriptor):
            if text:
                try:
                    sig = _Sig(text)
                    return sig.method() if method else sig.type()
                except (ValueError, IndexError):
                    continue
        return None

    fields = [f for f in cf.fields if not f.access & ACC_SYNTHETIC]
    if fields:
        t.append(f"\nFelder ({len(fields)})\n", style="bold cyan")
        for f in fields:
            typ = member_type(f, False) or f.descriptor
            t.append("  " + " ".join(_flags(f.access, _FIELD_FLAGS) + [typ, f.name]) + "\n")
    methods = [m for m in cf.methods if not m.access & (ACC_SYNTHETIC | ACC_BRIDGE)]
    hidden = len(cf.methods) - len(methods)
    if methods:
        t.append(f"\nKonstruktoren und Methoden ({len(methods)})\n", style="bold cyan")
        for m in methods:
            flags = _flags(m.access, _METHOD_FLAGS)
            if m.name == "<clinit>":
                t.append("  static {}\n")
                continue
            parsed = member_type(m, True)
            if parsed is None:
                t.append("  " + " ".join(flags + [m.name + m.descriptor]) + "\n")
                continue
            tparams, params, ret, throws = parsed
            if m.access & ACC_VARARGS and params and params[-1].endswith("[]"):
                params[-1] = params[-1][:-2] + "..."
            name = simple if m.name == "<init>" else m.name
            words = flags + ([tparams] if tparams else []) + ([] if m.name == "<init>" else [ret])
            line = " ".join(words + [f"{name}({', '.join(params)})"])
            throws = throws or [short_type(x) for x in m.exceptions]
            if throws:
                line += " throws " + ", ".join(throws)
            t.append("  " + line + "\n")
    if hidden:
        t.append(f"  ({plural(hidden, 'vom Compiler erzeugte Methode', 'vom Compiler erzeugte Methoden')}"
                 " ausgeblendet)\n", style="dim")
    return t


def resolve(prefix: str, name: str) -> str:
    path = name.strip()
    path = path.lstrip("/") if path.startswith("/") else prefix + path
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if not parts:
        raise ArchiveError("Leerer Name")
    if ".." in parts:
        raise ArchiveError("„..“ ist in Namen nicht erlaubt")
    return "/".join(parts)


def parent_prefix(prefix: str) -> str:
    p = prefix.rstrip("/").rpartition("/")[0]
    return p + "/" if p else ""


def basename(key: str) -> str:
    return key.rstrip("/").rpartition("/")[2]


def human_size(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def entries_text(n: int) -> str:
    return f"{n} Eintrag" if n == 1 else f"{n} Einträge"


def fmt_dt(dt) -> str:
    return "%04d-%02d-%02d %02d:%02d" % tuple(dt[:5])


def hexdump(data: bytes) -> str:
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        hx = " ".join(f"{b:02x}" for b in chunk)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{off:08x}  {hx:<47}  {asc}")
    return "\n".join(lines)


def is_zip_magic(head: bytes) -> bool:
    return head[:4] in (b"PK\x03\x04", b"PK\x05\x06")


def parse_dropped(text: str) -> list[str] | None:
    """Pfade aus eingefügtem Text, z. B. wenn man Dateien aus dem Dateimanager ins Terminal zieht."""
    text = text.strip()
    if not text:
        return None
    try:
        items = shlex.split(text)
    except ValueError:
        items = text.splitlines()
    paths = []
    for item in items:
        if item.startswith("file://"):
            item = urllib.parse.unquote(urllib.parse.urlparse(item).path)
        item = os.path.expanduser(item)
        if not os.path.exists(item):
            return None
        paths.append(os.path.abspath(item))
    return paths or None


def build_import_plan(arch: Archive, prefix: str, sources: list[str]):
    """→ ([(Ziel im Archiv, Quelldatei)], [leere Ordner]) für Dateien/Ordner von der Platte."""
    files: list[tuple[str, str]] = []
    dirs: list[str] = []
    for src in sources:
        src = os.path.abspath(src).rstrip(os.sep) or os.sep
        if os.path.isdir(src):
            parent = os.path.dirname(src)
            for root, dnames, fnames in os.walk(src):
                dnames.sort()
                rel = os.path.relpath(root, parent).replace(os.sep, "/")
                if not dnames and not fnames:
                    dirs.append(prefix + rel + "/")
                for f in sorted(fnames):
                    fp = os.path.join(root, f)
                    if os.path.isfile(fp):
                        files.append((f"{prefix}{rel}/{f}", fp))
        elif os.path.isfile(src):
            files.append((prefix + os.path.basename(src), src))
    for target, _ in files:
        if target not in arch.entries and arch.path_exists(target):
            raise ArchiveError(f"„{target}“ ist im Archiv ein Ordner")
    return files, dirs


def apply_import(arch: Archive, files: list[tuple[str, str]], dirs: list[str]) -> None:
    for target, src in files:
        with open(src, "rb") as f:
            data = f.read()
        if target in arch.entries:
            arch.set_data(target, data)          # Kompression/Rechte des Eintrags bleiben
        else:
            st = os.stat(src)
            arch.add_file(target, data, st.st_mode, st.st_mtime)
    for d in dirs:
        if not arch.path_exists(d):
            arch.add_dir(d)


def export_targets(arch: Archive, key: str, dest: str):
    """→ ([(Eintrag, Zielpfad)], Anzahl übersprungener unsicherer Pfade)."""
    cut = key.rstrip("/").rpartition("/")[0]
    cut = len(cut) + 1 if cut else 0
    names = [n for n in arch.entries if n.startswith(key)] if key.endswith("/") else [key]
    dest = os.path.realpath(dest)
    pairs, skipped = [], 0
    for n in names:
        target = os.path.normpath(os.path.join(dest, n[cut:]))
        if not target.startswith(dest + os.sep):   # Schutz vor „../“ oder absoluten Pfaden
            skipped += 1
            continue
        pairs.append((n, target))
    return pairs, skipped


def write_export(arch: Archive, pairs: list[tuple[str, str]], key: str, dest: str) -> int:
    if key.endswith("/"):
        cut = key.rstrip("/").rpartition("/")[0]
        os.makedirs(os.path.join(dest, key[len(cut) + 1 if cut else 0:]), exist_ok=True)
    written = 0
    for name, target in pairs:
        e = arch.entries[name]
        if e.is_dir:
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.islink(target):
            os.unlink(target)                      # nicht durch Symlinks hindurch schreiben
        with open(target, "wb") as f:
            f.write(arch.read(name))
        mode = (e.info.external_attr >> 16) & 0o777
        if e.info.create_system == 3 and mode:
            os.chmod(target, mode)
        t = time.mktime(tuple(e.info.date_time) + (0, 0, -1))
        os.utime(target, (t, t))
        written += 1
    return written


def packed_size(e: Entry) -> int | None:
    """Komprimierte Größe, solange der Eintrag unverändert aus der Datei stammt."""
    if e.src is None or e.data is not None or e.dirty or \
            (e.child is not None and e.child.dirty) or e.is_dir:
        return None
    return e.src.compress_size


def saving(e: Entry) -> float | None:
    """Ersparnis durch Kompression, 0.62 = 62 % kleiner."""
    packed = packed_size(e)
    if packed is None or e.size == 0:
        return None
    return 1 - packed / e.size


def packed_text(e: Entry) -> str:
    packed, rate = packed_size(e), saving(e)
    if packed is None:
        return "–"
    pct = 0 if rate is None else round(rate * 100)
    return human_size(packed) + (f" −{pct} %" if pct > 0 else f" +{-pct} %" if pct < 0 else "")


# Sortierung der Liste: Schlüssel → (Spalte, Beschriftung, absteigend als Vorgabe)
SORTS = {"name": ("name", "Name", False), "size": ("size", "Größe", True),
         "saving": ("packed", "Ersparnis", True), "date": ("date", "Datum", True)}
SORT_ORDER = ["name", "size", "saving", "date"]


def sort_files(files: list[tuple[str, Entry]], mode: str, desc: bool) -> list[tuple[str, Entry]]:
    """Sortiert Dateien; Einträge ohne Wert (z. B. ohne gepackte Größe) stehen immer am Ende."""
    by_name = sorted(files, key=lambda f: f[0].lower())
    if mode == "name":
        return list(reversed(by_name)) if desc else by_name
    value = {"size": lambda e: e.size, "saving": saving,
             "date": lambda e: tuple(e.info.date_time)}[mode]
    known = [f for f in by_name if value(f[1]) is not None]
    unknown = [f for f in by_name if value(f[1]) is None]
    return sorted(known, key=lambda f: value(f[1]), reverse=desc) + unknown


def archive_stats(arch: Archive) -> dict:
    """Zahlen für die Archiv-Info (ohne Inhalte zu lesen)."""
    files = [(n, e) for n, e in arch.entries.items() if not e.is_dir]
    dirs = {n for n, e in arch.entries.items() if e.is_dir}
    for n, _e in files:                       # Ordner, die nur in Pfaden stecken
        parts = n.split("/")[:-1]
        dirs.update("/".join(parts[:i]) + "/" for i in range(1, len(parts) + 1))
    packed = [packed_size(e) for _n, e in files]
    known = [(e.size, p) for (_n, e), p in zip(files, packed) if p is not None]
    dates = sorted(tuple(e.info.date_time) for _n, e in files)
    return {
        "files": len(files),
        "dirs": len(dirs),
        "size": sum(e.size for _n, e in files),
        "packed": sum(p for _s, p in known),
        "packed_of": sum(s for s, _p in known),
        "unknown": len(files) - len(known),
        "methods": Counter(COMPRESSION_NAMES.get(e.info.compress_type, str(e.info.compress_type))
                           for _n, e in files),
        "oldest": dates[0] if dates else None,
        "newest": dates[-1] if dates else None,
        "nested": sum(1 for n, e in files if e.child is not None
                      or os.path.splitext(n)[1].lower() in ARCHIVE_EXTS),
        "classes": [n for n, _e in files if n.lower().endswith(".class")],
        "encrypted": sum(1 for _n, e in files if e.src is not None and e.src.flag_bits & 0x1),
    }


def java_versions(arch: Archive, names: list[str],
                  cancelled: Callable[[], bool] = lambda: False) -> Counter:
    """Zählt die Java-Versionen von Klassendateien (liest nur die ersten 8 Bytes)."""
    versions: Counter = Counter()
    for n in names:
        if cancelled():
            break
        try:
            head = arch.head(n, 8)
        except Exception:
            continue
        if looks_like_class(n, head):
            versions[int.from_bytes(head[6:8], "big")] += 1
    return versions


@dataclass
class Problem:
    chain: tuple[str, ...]      # Pfad durch verschachtelte Archive bis zum Eintrag
    severity: str               # „Fehler“ oder „Warnung“
    message: str


def unsafe_path(name: str) -> bool:
    """Pfade, die beim Entpacken aus dem Zielordner führen könnten."""
    parts = name.replace("\\", "/").split("/")
    return name.startswith(("/", "\\")) or ".." in parts or bool(re.match(r"^[A-Za-z]:", name))


def check_archive(arch: Archive, chain: tuple[str, ...] = (), progress: Progress | None = None,
                  cancelled: Callable[[], bool] = lambda: False) -> tuple[int, list[Problem]]:
    """Prüft die CRCs aller Einträge so, wie sie in der Datei stehen, auch verschachtelt.

    Im Speicher geänderte Einträge werden übersprungen (sie haben noch keine Datei).
    Liefert (Anzahl geprüfter Dateien, Probleme).
    """
    problems: list[Problem] = []
    checked = 0
    if arch.zf is not None:
        counts = Counter(i.filename for i in arch.zf.infolist())
        for name, n in counts.items():
            if n > 1:
                problems.append(Problem(chain + (name,), "Warnung", f"{n}× im Archiv vorhanden"))
    items = list(arch.entries.items())
    for done, (name, e) in enumerate(items):
        if cancelled():
            break
        path = chain + (name,)
        if progress and not chain:
            progress("Prüfe", done, len(items), name)
        if unsafe_path(name):
            problems.append(Problem(path, "Warnung", "unsicherer Pfad (führt beim Entpacken "
                                                      "aus dem Zielordner)"))
        if e.is_dir:
            continue
        if e.child is not None:                       # schon geöffnet: dessen Stand prüfen
            n, sub = check_archive(e.child, path, None, cancelled)
            checked += n
            problems.extend(sub)
            if e.child.dirty or e.data is not None or e.src is None:
                continue
        if e.data is not None or e.src is None:
            continue
        if e.src.flag_bits & 0x1:
            problems.append(Problem(path, "Warnung", "verschlüsselt, nicht geprüft"))
            continue
        if e.src.compress_type not in SUPPORTED_COMPRESSION:
            problems.append(Problem(path, "Warnung", "Kompression "
                                    f"{e.src.compress_type} wird nicht unterstützt, nicht geprüft"))
            continue
        nested: bytearray | None = None
        try:
            with arch.zf.open(e.src) as member:     # zipfile prüft die CRC am Ende
                first = True
                while chunk := member.read(1 << 20):
                    if first:
                        first = False
                        if is_zip_magic(chunk[:4]) and e.child is None:
                            nested = bytearray()
                    if nested is not None:
                        nested += chunk
            checked += 1
        except Exception as ex:
            msg = str(ex) or type(ex).__name__
            if "Bad CRC-32" in msg:
                msg = "Prüfsumme (CRC-32) stimmt nicht – der Inhalt ist beschädigt"
            elif isinstance(ex, zlib.error):
                msg = f"lässt sich nicht entpacken ({msg})"
            problems.append(Problem(path, "Fehler", msg))
            continue
        if nested is not None:
            try:
                inner = Archive.from_bytes(bytes(nested), basename(name))
            except Exception as ex:
                problems.append(Problem(path, "Fehler", f"sieht aus wie ein Archiv, lässt sich "
                                                        f"aber nicht öffnen: {ex}"))
                continue
            n, sub = check_archive(inner, path, None, cancelled)
            checked += n
            problems.extend(sub)
    if progress and not chain:
        progress("Prüfe", len(items), len(items), "")
    problems.sort(key=lambda p: (p.severity != "Fehler", [c.lower() for c in p.chain]))
    return checked, problems


def plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def dir_of(name: str) -> str:
    """Ordner, in dem ein Eintrag liegt („a/b/c.txt“ → „a/b/“)."""
    head = name.rstrip("/").rpartition("/")[0]
    return head + "/" if head else ""


@dataclass
class Change:
    kind: str                   # neu, gelöscht, geändert, umbenannt
    chain: tuple[str, ...]      # Pfad durch verschachtelte Archive bis zum Eintrag
    archive: Archive
    entry: Entry | None = None  # None bei gelöschten Einträgen
    old_name: str | None = None # bei umbenannten Einträgen
    modified: bool = False      # Inhalt geändert (auch bei umbenannten)
    note: str = ""              # z. B. „Kompression: Deflate → gespeichert“


def collect_changes(arch: Archive, chain: tuple[str, ...] = ()) -> list[Change]:
    """Vergleicht ein Archiv (rekursiv) mit seinem Stand beim Öffnen bzw. letzten Speichern."""
    out: list[Change] = []
    present: set[str] = set()
    for name, e in arch.entries.items():
        path = chain + (name,)
        if e.base_name is None:
            if e.is_dir and any(b.startswith(name) for b in arch.base_names):
                continue     # Ordner gab es schon (nur nicht als eigener Eintrag)
            out.append(Change("neu", path, arch, e))
            continue
        present.add(e.base_name)
        renamed = e.base_name != name
        if e.child is not None and e.child.dirty:
            if renamed:
                out.append(Change("umbenannt", path, arch, e, e.base_name))
            out.extend(collect_changes(e.child, path))
            continue
        modified = False
        if e.data is not None and not e.is_dir and e.data is not e.base_data:
            try:
                modified = e.data != arch.base_bytes(e)
            except Exception:
                modified = True
        note = ""
        if not e.is_dir and e.base_compress is not None \
                and e.info.compress_type != e.base_compress:
            note = (f"Kompression: {COMPRESSION_NAMES.get(e.base_compress, e.base_compress)} → "
                    f"{COMPRESSION_NAMES.get(e.info.compress_type, e.info.compress_type)}")
        if renamed:
            out.append(Change("umbenannt", path, arch, e, e.base_name, modified, note))
        elif modified or note:
            out.append(Change("geändert", path, arch, e, modified=modified, note=note))
    for gone in arch.base_names - present:
        out.append(Change("gelöscht", chain + (gone,), arch))
    if arch.comment != arch.base_comment:
        out.append(Change("kommentar", chain + ("(Archivkommentar)",), arch))
    out.sort(key=lambda c: [p.lower() for p in c.chain])
    return out


CHANGE_STYLE = {"neu": ("+", "bold green"), "gelöscht": ("−", "bold red"),
                "entfernt": ("−", "bold red"),
                "geändert": ("~", "bold yellow"), "umbenannt": ("→", "bold cyan"),
                "kommentar": ("~", "bold yellow")}


def render_change(c: Change) -> Text:
    sign, style = CHANGE_STYLE[c.kind]
    t = Text()
    t.append(f"{sign} ", style=style)
    for i, part in enumerate(c.chain):
        if i:
            t.append(" › ", style="dim")
        t.append(part, style="magenta" if i < len(c.chain) - 1 else "")
    if c.kind == "umbenannt":
        t.append(f"   (vorher {c.old_name}{', Inhalt geändert' if c.modified else ''})", style="dim")
    if c.note:
        t.append(f"   ({c.note})", style="dim")
    return t


def change_details(c: Change, max_lines: int = 3000) -> Text:
    """Beschreibung bzw. Diff einer Änderung."""
    t = Text()
    name = c.chain[-1]
    if c.kind == "gelöscht":
        return Text(f"„{name}“ wird aus dem Archiv entfernt.")
    if c.kind == "kommentar":
        old, new = c.archive.base_comment, c.archive.comment
        t.append("Archivkommentar geändert\n\n")
        if not old:
            t.append("Neu:\n", style="dim")
            t.append(c.archive.comment_text(new), style="green")
        elif not new:
            t.append("Entfernt:\n", style="dim")
            t.append(c.archive.comment_text(old), style="red")
        else:
            t.append_text(content_diff(c.archive.comment_text(old).encode(),
                                       c.archive.comment_text(new).encode(),
                                       "", "vorher", "nachher"))
        return t
    e = c.entry
    if e.is_dir:
        return Text("Neuer Ordner." if c.kind == "neu" else f"Ordner umbenannt: {c.old_name} → {name}")
    if c.kind == "umbenannt":
        t.append(f"Umbenannt: {c.old_name} → {name}\n\n")
    if c.note:
        t.append(c.note + "\n\n")
    if c.kind in ("umbenannt", "geändert") and not c.modified:
        return t
    try:
        new = c.archive.read(name)
        old = None if c.kind == "neu" else (c.archive.base_bytes(e) or b"")
    except Exception as ex:
        return Text(f"Inhalt nicht lesbar: {ex}")
    t.append_text(content_diff(old, new, name, "vorher", "nachher", max_lines))
    return t


def content_lines(data: bytes, name: str) -> list[str] | None:
    """Vergleichbare Zeilen: Text, bei .class-Dateien die lesbare Zusammenfassung."""
    if looks_like_class(name, data[:8]):
        try:
            return render_class(parse_class(data)).plain.splitlines()
        except Exception:
            return None
    decoded = decode_text(data)
    return decoded[0].splitlines() if decoded else None


def content_diff(old: bytes | None, new: bytes | None, name: str, old_label: str,
                 new_label: str, max_lines: int = 3000) -> Text:
    """Farbiges Diff zweier Fassungen; None heißt: diese Fassung gibt es nicht."""
    t = Text()
    old_lines = [] if old is None else content_lines(old, name)
    new_lines = [] if new is None else content_lines(new, name)
    if old_lines is None or new_lines is None:
        if old is None:
            t.append(f"Neue Binärdatei, {human_size(len(new))}")
        elif new is None:
            t.append(f"Binärdatei, {human_size(len(old))}")
        elif len(old) == len(new):
            t.append(f"Binärdatei, gleich groß ({human_size(len(new))}), Inhalt unterschiedlich")
        else:
            t.append(f"Binärdatei: {human_size(len(old))} → {human_size(len(new))}")
        return t
    if looks_like_class(name, (new or old or b"")[:8]):
        t.append("Vergleich der Klassen-Zusammenfassung (Bytecode nicht verglichen)\n\n",
                 style="dim")
    diff = list(difflib.unified_diff(old_lines, new_lines, old_label, new_label,
                                     lineterm="", n=3))
    if not diff:
        t.append("Nur Zeilenenden, Zeichenkodierung oder Bytecode geändert.")
        return t
    for line in diff[:max_lines]:
        style = ("bold" if line.startswith(("+++", "---")) else
                 "green" if line.startswith("+") else
                 "red" if line.startswith("-") else
                 "cyan" if line.startswith("@@") else "")
        t.append(line + "\n", style=style)
    if len(diff) > max_lines:
        t.append(f"… {len(diff) - max_lines} weitere Zeilen", style="dim")
    return t


# --- Zwei Archive vergleichen ------------------------------------------------------------

@dataclass
class DiffItem:
    kind: str                   # neu (nur in B), entfernt (nur in A), geändert
    chain: tuple[str, ...]      # Pfad, durch verschachtelte Archive hindurch
    a: Archive | None           # Archiv auf Seite A, das den Eintrag enthält
    b: Archive | None
    meta_only: bool = False     # verschachteltes Archiv mit gleichem Inhalt, andere Metadaten


def entry_fingerprint(arch: Archive, name: str) -> tuple[int, int] | None:
    """(Größe, CRC) des Inhalts; None, wenn nur ein geöffnetes, geändertes Archiv es weiß."""
    e = arch.entries[name]
    if e.child is not None and e.child.dirty:
        return None
    if e.data is not None:
        return len(e.data), zlib.crc32(e.data)
    if e.src is not None:
        return e.src.file_size, e.src.CRC
    return 0, 0


def nested_archive(arch: Archive, name: str) -> Archive | None:
    e = arch.entries[name]
    if e.child is not None:
        return e.child
    try:
        if is_zip_magic(arch.head(name, 4)):
            return Archive.from_bytes(arch.read(name), basename(name))
    except Exception:
        pass
    return None


def compare_archives(a: Archive, b: Archive, chain: tuple[str, ...] = (),
                     cancelled: Callable[[], bool] = lambda: False) -> list[DiffItem]:
    """Unterschiede von A nach B, auch in verschachtelten Archiven. Ordner zählen nicht."""
    files_a = {n for n, e in a.entries.items() if not e.is_dir}
    files_b = {n for n, e in b.entries.items() if not e.is_dir}
    out: list[DiffItem] = []
    for name in sorted(files_a | files_b, key=str.lower):
        if cancelled():
            break
        path = chain + (name,)
        if name not in files_b:
            out.append(DiffItem("entfernt", path, a, None))
            continue
        if name not in files_a:
            out.append(DiffItem("neu", path, None, b))
            continue
        fa = entry_fingerprint(a, name)
        if fa is not None and fa == entry_fingerprint(b, name):
            continue
        inner_a, inner_b = nested_archive(a, name), nested_archive(b, name)
        if inner_a is not None and inner_b is not None:
            inner = compare_archives(inner_a, inner_b, path, cancelled)
            out.extend(inner or [DiffItem("geändert", path, a, b, meta_only=True)])
            continue
        out.append(DiffItem("geändert", path, a, b))
    return out


def render_diff_item(d: DiffItem) -> Text:
    sign, style = CHANGE_STYLE[d.kind]
    t = Text()
    t.append(f"{sign} ", style=style)
    for i, part in enumerate(d.chain):
        if i:
            t.append(" › ", style="dim")
        t.append(part, style="magenta" if i < len(d.chain) - 1 else "")
    if d.meta_only:
        t.append("   (nur Metadaten)", style="dim")
    return t


def diff_item_details(d: DiffItem) -> Text:
    if d.meta_only:
        return Text("Inhalt gleich. Nur Metadaten des Archivs unterscheiden sich, z. B. "
                    "Zeitstempel, Reihenfolge oder Kompression der Einträge.")
    name = d.chain[-1]
    try:
        old = d.a.read(name) if d.a is not None else None
        new = d.b.read(name) if d.b is not None else None
    except Exception as ex:
        return Text(f"Inhalt nicht lesbar: {ex}")
    t = Text()
    if d.kind == "neu":
        t.append("Nur in B.\n\n", style="bold")
    elif d.kind == "entfernt":
        t.append("Nur in A.\n\n", style="bold")
    t.append_text(content_diff(old, new, name, "A", "B"))
    return t


def resolve_inner_path(arch: Archive, path: str) -> tuple[str, ...] | None:
    """Löst einen Pfad im Archiv auf, auch durch verschachtelte Archive hindurch.

    Liefert die Kette für open_location: Einträge der verschachtelten Archive, zuletzt die
    Datei, den Ordner („…/“) oder „“ für die Wurzel des letzten Archivs. None = nicht gefunden.
    """
    parts = [p for p in path.strip().split("/") if p not in ("", ".")]
    if not parts:
        return ("",)
    for i in range(1, len(parts) + 1):
        cand = "/".join(parts[:i])
        e = arch.entries.get(cand)
        if e is not None and not e.is_dir:
            rest = "/".join(parts[i:])
            child = e.child
            if child is None:
                try:
                    if not is_zip_magic(arch.head(cand, 4)):
                        return (cand,) if not rest else None
                    child = e.child = Archive.from_bytes(arch.read(cand), basename(cand))
                except Exception:
                    return None
            sub = resolve_inner_path(child, rest)
            return (cand,) + sub if sub is not None else None
        if not any(n.startswith(cand + "/") for n in arch.entries):
            return None
    return ("/".join(parts) + "/",)


def resolve_start(arch: Archive, path: str) -> tuple[tuple[str, ...], int | None] | None:
    """Wie resolve_inner_path, versteht zusätzlich „PFAD:ZEILE“ (Zeile ab 1)."""
    chain = resolve_inner_path(arch, path)
    if chain is not None:
        return chain, None
    m = re.fullmatch(r"(.*):(\d+)", path.strip())
    if m:
        chain = resolve_inner_path(arch, m.group(1))
        if chain is not None and chain[-1] and not chain[-1].endswith("/"):
            return chain, max(int(m.group(2)) - 1, 0)
    return None


def split_archive_arg(arg: str) -> tuple[str, str | None]:
    """„app.jar/BOOT-INF/x.yml“ → („app.jar“, „BOOT-INF/x.yml“), wenn app.jar eine Datei ist."""
    if os.path.exists(arg):
        return arg, None
    head, tail = arg, ""
    while head and head != os.sep:
        head, part = os.path.split(head)
        tail = part + ("/" + tail if tail else "")
        if os.path.isfile(head):
            return head, tail
    return arg, None


@dataclass
class Hit:
    chain: tuple[str, ...]      # Einträge von der Wurzel bis zur Datei, verschachtelte Archive dazwischen
    line: int | None            # 0-basiert; None = Treffer im Dateinamen
    col: int = 0
    length: int = 0
    text: str = ""


def make_matcher(query: str, regex: bool = False,
                 case: bool = False) -> Callable[[str], Iterator[tuple[int, int]]]:
    try:
        pattern = re.compile(query if regex else re.escape(query), 0 if case else re.IGNORECASE)
    except re.error as ex:
        raise ArchiveError(f"Ungültiger regulärer Ausdruck: {ex}") from None

    def find(s: str) -> Iterator[tuple[int, int]]:
        for m in pattern.finditer(s):
            if m.end() > m.start():
                yield m.start(), m.end() - m.start()
    return find


def search_archive(arch: Archive, matcher, chain: tuple[str, ...] = (),
                   cancelled: Callable[[], bool] = lambda: False) -> Iterator[Hit]:
    """Durchsucht Dateinamen und Textinhalte, auch in verschachtelten Archiven."""
    for name, e in list(arch.entries.items()):
        if cancelled():
            return
        if e.is_dir:
            continue
        path = chain + (name,)
        for col, length in matcher(name):
            yield Hit(path, None, col, length, name)
            break
        try:
            if e.child is not None:
                yield from search_archive(e.child, matcher, path, cancelled)
                continue
            if is_zip_magic(arch.head(name, 4)):
                child = Archive.from_bytes(arch.read(name), basename(name))
                yield from search_archive(child, matcher, path, cancelled)
                continue
            if e.size > MAX_EDIT_SIZE:
                continue
            decoded = decode_text(arch.read(name))
        except Exception:          # kaputte oder verschlüsselte Einträge überspringen
            continue
        if decoded is None:
            continue
        for i, line in enumerate(decoded[0].splitlines()):   # wie der Editor Zeilen zählt
            for col, length in matcher(line):
                yield Hit(path, i, col, length, line)


# --------------------------------------------------------------------------------------------
# Dialoge
# --------------------------------------------------------------------------------------------

class InputScreen(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def __init__(self, title: str, prompt: str, value: str = ""):
        super().__init__()
        self._title, self._prompt, self._value = title, prompt, value

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self._title, style="bold"))
            yield Label(Text(self._prompt))
            yield Input(value=self._value, id="dlg-input")

    def on_mount(self) -> None:
        self.query_one("#dlg-input", Input).focus()

    @on(Input.Submitted, "#dlg-input")
    def _submit(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ChoiceScreen(ModalScreen[str | None]):
    """Frage mit Knöpfen. choices: (id, Beschriftung, Variante, Taste)."""
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def __init__(self, question: str, choices: list[tuple[str, str, str, str]]):
        super().__init__()
        self._question, self._choices = question, choices

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self._question))
            with Horizontal(classes="buttons"):
                for cid, label, variant, key in self._choices:
                    yield Button(Text(f"{label} [{key}]"), id=f"choice-{cid}", variant=variant)

    def on_mount(self) -> None:
        self.query(Button).first().focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id.removeprefix("choice-"))

    def on_key(self, event) -> None:
        for cid, _label, _variant, key in self._choices:
            if event.key == key:
                event.stop()
                self.dismiss(cid)
                return

    def action_cancel(self) -> None:
        self.dismiss(None)


class PathSuggester(Suggester):
    """Vervollständigt Pfade auf der Platte (mit → übernehmen)."""

    def __init__(self, dirs_only: bool = False):
        super().__init__(use_cache=False, case_sensitive=True)
        self.dirs_only = dirs_only

    async def get_suggestion(self, value: str) -> str | None:
        d, part = os.path.split(os.path.expanduser(value))
        if not part:
            return None
        try:
            names = sorted(os.listdir(d or "."))
        except OSError:
            return None
        for n in names:
            if n.startswith(part):
                isdir = os.path.isdir(os.path.join(d, n))
                if self.dirs_only and not isdir:
                    continue
                return value + n[len(part):] + ("/" if isdir else "")
        return None


class DirsOnlyTree(DirectoryTree):
    def filter_paths(self, paths):
        return [p for p in paths if p.is_dir()]


class PathScreen(ModalScreen[str | None]):
    """Pfad auf der Platte wählen: tippen (mit Vervollständigung) oder im Baum auswählen."""
    BINDINGS = [Binding("escape", "cancel", "Abbrechen"),
                Binding("ctrl+up", "parent", "Ordner hoch")]

    def __init__(self, title: str, hint: str, start_dir: str, dirs_only: bool = False):
        super().__init__()
        self._title, self._hint, self._dirs_only = title, hint, dirs_only
        self._start = start_dir if os.path.isdir(start_dir) else os.path.expanduser("~")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog picker"):
            yield Label(Text(self._title, style="bold"))
            yield Label(Text(self._hint + "\nEnter im Feld übernimmt · → vervollständigt · "
                             "Tab wechselt zum Baum", style="dim"))
            yield Input(value=self._start.rstrip("/") + "/", id="path", select_on_focus=False,
                        suggester=PathSuggester(self._dirs_only))
            yield (DirsOnlyTree if self._dirs_only else DirectoryTree)(self._start, id="tree")
        yield Footer()

    def on_mount(self) -> None:
        inp = self.query_one("#path", Input)
        inp.focus()
        inp.cursor_position = len(inp.value)

    @on(Input.Changed, "#path")
    def _changed(self, event: Input.Changed) -> None:
        p = os.path.expanduser(event.value)
        if event.value.endswith("/") and os.path.isdir(p):
            tree = self.query_one("#tree", DirectoryTree)
            if os.path.realpath(str(tree.path)) != os.path.realpath(p):
                tree.path = p

    @on(DirectoryTree.FileSelected)
    def _file_selected(self, event: DirectoryTree.FileSelected) -> None:
        event.stop()
        self.dismiss(str(event.path))

    @on(DirectoryTree.DirectorySelected)
    def _dir_selected(self, event: DirectoryTree.DirectorySelected) -> None:
        event.stop()
        inp = self.query_one("#path", Input)
        inp.value = str(event.path).rstrip("/") + "/"
        inp.cursor_position = len(inp.value)

    @on(Input.Submitted, "#path")
    def _submit(self, event: Input.Submitted) -> None:
        event.stop()
        value = event.value.strip()
        if not value:
            return
        p = os.path.abspath(os.path.expanduser(value))
        if self._dirs_only:
            if os.path.exists(p) and not os.path.isdir(p):
                self.notify("Das ist kein Ordner.", severity="error")
                return
        elif not os.path.exists(p):
            self.notify("Gibt es nicht.", severity="error")
            return
        self.dismiss(p)

    def action_parent(self) -> None:
        inp = self.query_one("#path", Input)
        cur = os.path.expanduser(inp.value).rstrip("/")
        if not os.path.isdir(cur):
            cur = os.path.dirname(cur)
        inp.value = (os.path.dirname(cur).rstrip("/") or "") + "/"
        inp.cursor_position = len(inp.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class CommentScreen(ModalScreen[str | None]):
    """Archivkommentar bearbeiten; Strg+S übernimmt, Esc bricht ab."""
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def __init__(self, label: str, text: str):
        super().__init__()
        self._label, self._text = label, text

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog comment"):
            yield Label(Text(f"Kommentar von {self._label}", style="bold"))
            yield Label(Text("Wird als UTF-8 gespeichert. Strg+S übernimmt, Esc bricht ab.",
                             style="dim"))
            yield TextArea(self._text, id="commenttext", soft_wrap=True)
            with Horizontal(classes="buttons"):
                yield Button(Text("Übernehmen [Strg+S]"), id="apply", variant="primary")
                yield Button(Text("Abbrechen [Esc]"), id="cancel")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(TextArea).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "apply":
            self.action_apply()
        else:
            self.dismiss(None)

    def action_apply(self) -> None:
        self.dismiss(self.query_one(TextArea).text)

    def action_cancel(self) -> None:
        self.dismiss(None)


class InfoScreen(ModalScreen[None]):
    """Zahlen zum geöffneten Archiv; k bearbeitet den Kommentar."""
    BINDINGS = [Binding("escape", "close", "Schließen"),
                Binding("k", "comment", "Kommentar bearbeiten")]

    def __init__(self, arch: Archive, label: str, disk_size: int | None):
        super().__init__()
        self.arch, self.label, self.disk_size = arch, label, disk_size
        self.versions: Counter | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog info"):
            yield Label(Text(f"Archiv-Info: {self.label}", style="bold"))
            with VerticalScroll(id="infobox"):
                yield Static(id="infobody")
            with Horizontal(classes="buttons"):
                yield Button(Text("Kommentar bearbeiten [k]"), id="comment",
                             disabled=self.arch.read_only)
                yield Button(Text("Schließen [Esc]"), id="close", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#close", Button).focus()
        self.render_info()
        classes = archive_stats(self.arch)["classes"]
        if classes:
            self.run_worker(lambda: self._scan(classes), thread=True, group="info")

    def _scan(self, classes: list[str]) -> None:
        worker = get_current_worker()
        versions = java_versions(self.arch, classes, lambda: worker.is_cancelled)
        if not worker.is_cancelled:
            self.app.call_from_thread(self._scanned, versions)

    def _scanned(self, versions: Counter) -> None:
        self.versions = versions
        self.render_info()

    def render_info(self) -> None:
        st = archive_stats(self.arch)
        t = Text()

        def row(label: str, value: str, style: str = "") -> None:
            t.append(f"{label:<22}", style="dim")
            t.append(value + "\n", style=style)

        row("Dateien", str(st["files"]))
        row("Ordner", str(st["dirs"]))
        row("Größe entpackt", human_size(st["size"]))
        if st["packed_of"]:
            rate = 1 - st["packed"] / st["packed_of"]
            packed = f"{human_size(st['packed'])} (Ersparnis {round(rate * 100)} %)"
            if st["unknown"]:
                packed += f", ohne {plural(st['unknown'], 'geänderte Datei', 'geänderte Dateien')}"
            row("Größe gepackt", packed)
        if self.disk_size is not None:
            row("Auf der Platte", human_size(self.disk_size))
        if st["methods"]:
            row("Kompression", ", ".join(f"{m} {n}×" for m, n in st["methods"].most_common()))
        if st["oldest"]:
            row("Zeitraum", f"{fmt_dt(st['oldest'])} bis {fmt_dt(st['newest'])}")
        if st["nested"]:
            row("Verschachtelte Archive", str(st["nested"]))
        if st["classes"]:
            if self.versions is None:
                found = "wird ermittelt …"
            else:
                found = ", ".join(f"{java_version(major, 0)}: {n}"
                                  for major, n in sorted(self.versions.items(), reverse=True))
            row("Java-Klassen", f"{len(st['classes'])} ({found})")
        if st["encrypted"]:
            row("Verschlüsselt", plural(st["encrypted"], "Eintrag", "Einträge"), "bold red")
        if self.arch.read_only:
            row("Nur lesen", self.arch.read_only_reason, "bold red")
        if self.arch.dirty:
            row("Ungespeichert", "ja, die Zahlen zeigen den aktuellen Stand", "bold yellow")
        t.append("\nKommentar", style="bold")
        if self.arch.comment != self.arch.base_comment:
            t.append(" (geändert)", style="bold yellow")
        t.append("\n")
        comment = self.arch.comment_text()
        t.append(comment if comment else "(kein Kommentar)", style="" if comment else "dim")
        self.query_one("#infobody", Static).update(t)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "comment":
            self.action_comment()
        else:
            self.action_close()

    def action_comment(self) -> None:
        if self.arch.read_only:
            self.notify(f"Schreibgeschützt: Archiv {self.arch.read_only_reason}.",
                        severity="error")
            return
        self.app.push_screen(CommentScreen(self.label, self.arch.comment_text()),
                             self._comment_done)

    def _comment_done(self, text: str | None) -> None:
        if text is None or text == self.arch.comment_text():
            return
        try:
            self.app.change_comment(self.arch, text)
        except ArchiveError as ex:
            self.notify(str(ex), severity="error")
            return
        self.render_info()

    def action_close(self) -> None:
        self.workers.cancel_group(self, "info")
        self.dismiss(None)


class CheckScreen(ModalScreen[tuple[str, ...] | None]):
    """Prüft das ganze Archiv im Hintergrund und listet die Probleme."""
    BINDINGS = [Binding("escape", "close", "Abbrechen / Schließen")]

    def __init__(self, root: Archive, label: str):
        super().__init__()
        self.root, self.label = root, label
        self.problems: list[Problem] = []
        self.running = True
        self.cancel_event = threading.Event()

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog review"):
            yield Label(Text(f"Archiv prüfen: {self.label}", style="bold"))
            yield ProgressBar(total=100, show_eta=False, id="checkprogress")
            yield Label(Text("Prüfe …", style="dim"), id="checkstatus")
            yield OptionList(id="problems")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#problems", OptionList).focus()
        last = [0.0]

        def progress(_phase: str, done: int, total: int, name: str) -> None:
            now = time.monotonic()
            if now - last[0] >= 0.05 or done >= total:
                last[0] = now
                self.app.call_from_thread(self._progress, done, total, name)

        def work() -> None:
            checked, problems = check_archive(self.root, progress=progress,
                                              cancelled=self.cancel_event.is_set)
            self.app.call_from_thread(self._done, checked, problems)

        self.run_worker(work, thread=True, group="check")

    def _progress(self, done: int, total: int, name: str) -> None:
        self.query_one(ProgressBar).update(progress=100 * done / total if total else 100)
        self.query_one("#checkstatus", Label).update(
            Text(f"Prüfe {min(done + 1, total)}/{total}" + (f": {name}" if name else ""),
                 style="dim"))

    def _done(self, checked: int, problems: list[Problem]) -> None:
        self.running = False
        self.problems = problems
        self.query_one(ProgressBar).update(progress=100)
        errors = sum(1 for p in problems if p.severity == "Fehler")
        warnings = len(problems) - errors
        head = "Abgebrochen. " if self.cancel_event.is_set() else ""
        head += f"{plural(checked, 'Datei', 'Dateien')} geprüft"
        if not problems:
            text = Text(head + " – alles in Ordnung.", style="bold green")
        else:
            text = Text(head + ": ", style="bold")
            if errors:
                text.append(plural(errors, "Fehler", "Fehler"), style="bold red")
                if warnings:
                    text.append(", ")
            if warnings:
                text.append(plural(warnings, "Warnung", "Warnungen"), style="bold yellow")
            text.append(". Enter springt zum Eintrag.", style="dim")
        self.query_one("#checkstatus", Label).update(text)
        options = []
        for p in problems:
            t = Text()
            t.append(f"{p.severity:<8}", style="bold red" if p.severity == "Fehler"
                     else "bold yellow")
            for i, part in enumerate(p.chain):
                if i:
                    t.append(" › ", style="dim")
                t.append(part, style="magenta" if i < len(p.chain) - 1 else "")
            t.append(f"  {p.message}", style="dim")
            options.append(Option(t))
        problem_list = self.query_one(OptionList)
        problem_list.add_options(options)
        if options:
            problem_list.highlighted = 0

    @on(OptionList.OptionSelected, "#problems")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.problems[event.option_index].chain)

    def action_close(self) -> None:
        if self.running:
            self.cancel_event.set()
            self.query_one("#checkstatus", Label).update(
                Text("Wird abgebrochen …", style="bold yellow"))
            return
        self.dismiss(None)


class SaveScreen(ModalScreen[None]):
    """Fortschritt beim Speichern; Esc bricht ab, ohne die Datei anzutasten."""
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def __init__(self, path: str):
        super().__init__()
        self.path = path
        self.cancel_event = threading.Event()

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(f"Speichere {os.path.basename(self.path)} …", style="bold"))
            yield ProgressBar(total=100, show_eta=False, id="saveprogress")
            yield Label("", id="savedetail")
        yield Footer()

    def show_progress(self, phase: str, done: int, total: int, name: str) -> None:
        if self.cancel_event.is_set():
            return
        # Schreiben zählt 80 %, Prüfen 20 %
        share = done / total if total else 1.0
        percent = share * 80 if phase == "Schreibe" else 80 + share * 20
        self.query_one(ProgressBar).update(progress=percent)
        detail = f"{phase} {done + (phase == 'Schreibe')}/{total}" + (f": {name}" if name else "")
        self.query_one("#savedetail", Label).update(Text(detail, style="dim"))

    def action_cancel(self) -> None:
        self.cancel_event.set()
        self.query_one("#savedetail", Label).update(Text("Wird abgebrochen …", style="bold yellow"))


class ReviewScreen(ModalScreen[bool]):
    """Zeigt alle ungespeicherten Änderungen; s oder Strg+S speichert."""
    BINDINGS = [Binding("escape", "cancel", "Zurück"),
                Binding("s", "save", "Speichern")]

    def __init__(self, changes: list[Change], path: str):
        super().__init__()
        self.changes, self.path = changes, path

    def compose(self) -> ComposeResult:
        counts: dict[str, int] = {}
        for c in self.changes:
            counts[c.kind] = counts.get(c.kind, 0) + 1
        summary = ", ".join(f"{n} {kind}" for kind, n in counts.items()) or \
            "Keine inhaltlichen Änderungen (nur bearbeitet und wieder zurückgesetzt)."
        with Vertical(classes="dialog review"):
            yield Label(Text(f"Änderungen in {os.path.basename(self.path)}", style="bold"))
            yield Label(Text(summary, style="dim"))
            with Horizontal(id="reviewbody"):
                yield OptionList(*[Option(render_change(c)) for c in self.changes], id="changes")
                with VerticalScroll(id="diffbox"):
                    yield Static(id="diff")
            with Horizontal(classes="buttons"):
                yield Button(Text("Speichern [s]"), id="save", variant="primary")
                yield Button(Text("Zurück [Esc]"), id="back")
        yield Footer()

    def on_mount(self) -> None:
        changes = self.query_one("#changes", OptionList)
        changes.focus()
        if self.changes:
            changes.highlighted = 0
        else:
            self.query_one("#save", Button).focus()

    @on(OptionList.OptionHighlighted, "#changes")
    def _show(self, event: OptionList.OptionHighlighted) -> None:
        self.query_one("#diff", Static).update(change_details(self.changes[event.option_index]))
        self.query_one("#diffbox").scroll_home(animate=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "save")

    def action_save(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class CompareScreen(ModalScreen[tuple[str, ...] | None]):
    """Unterschiede zwischen dem geöffneten Archiv (A) und einer Datei von der Platte (B)."""
    BINDINGS = [Binding("escape", "cancel", "Schließen")]

    def __init__(self, a: Archive, a_label: str, b_path: str):
        super().__init__()
        self.a, self.a_label, self.b_path = a, a_label, b_path
        self.items: list[DiffItem] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog review"):
            yield Label(Text("Archive vergleichen", style="bold"))
            legend = Text()
            legend.append("A: ", style="bold")
            legend.append(self.a_label + (" (mit ungespeicherten Änderungen)" if self.a.dirty
                                          else ""))
            legend.append("\nB: ", style="bold")
            legend.append(self.b_path)
            yield Label(legend)
            yield Label(Text("Vergleiche …", style="dim"), id="cmpstatus")
            with Horizontal(id="cmpbody"):
                yield OptionList(id="diffs")
                with VerticalScroll(id="cmpbox"):
                    yield Static(id="cmpdiff")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#diffs", OptionList).focus()
        self.run_worker(self._compare, thread=True, exclusive=True, group="compare")

    def _compare(self) -> None:
        worker = get_current_worker()
        try:
            b = Archive.open_path(self.b_path)
            if b.zf is None:
                raise ArchiveError("Datei gibt es nicht")
            items = compare_archives(self.a, b, cancelled=lambda: worker.is_cancelled)
        except Exception as ex:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, ex)
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._done, items)

    def _failed(self, ex: Exception) -> None:
        self.query_one("#cmpstatus", Label).update(
            Text(f"B lässt sich nicht öffnen: {ex}", style="bold red"))

    def _done(self, items: list[DiffItem]) -> None:
        self.items = items
        counts: dict[str, int] = {}
        for d in items:
            counts[d.kind] = counts.get(d.kind, 0) + 1
        summary = ", ".join(f"{n} {kind}" for kind, n in counts.items())
        self.query_one("#cmpstatus", Label).update(
            Text(f"Von A nach B: {summary}. Enter springt zur Datei in A." if items
                 else "Keine Unterschiede im Inhalt.", style="dim"))
        diffs = self.query_one("#diffs", OptionList)
        diffs.add_options([Option(render_diff_item(d)) for d in items])
        if items:
            diffs.highlighted = 0

    @on(OptionList.OptionHighlighted, "#diffs")
    def _show(self, event: OptionList.OptionHighlighted) -> None:
        self.query_one("#cmpdiff", Static).update(diff_item_details(self.items[event.option_index]))
        self.query_one("#cmpbox").scroll_home(animate=False)

    @on(OptionList.OptionSelected, "#diffs")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        d = self.items[event.option_index]
        if d.a is None:
            self.notify("Nur in B – im geöffneten Archiv gibt es die Datei nicht.")
            return
        self.dismiss(d.chain)

    def action_cancel(self) -> None:
        self.workers.cancel_group(self, "compare")
        self.dismiss(None)


class SearchScreen(ModalScreen[Hit | None]):
    """Sucht im ganzen Archiv; Enter auf einem Treffer springt dorthin."""
    MAX_HITS = 2000
    BINDINGS = [Binding("escape", "cancel", "Schließen"),
                Binding("ctrl+t", "toggle('case')", "Groß/klein"),
                Binding("ctrl+g", "toggle('regex')", "Regex")]

    def __init__(self, root: Archive, query: str = "", case: bool = False, regex: bool = False):
        super().__init__()
        self.root = root
        self._query, self._case, self._regex = query, case, regex
        self.hits: list[Hit] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog picker"):
            yield Label(Text("Im Archiv suchen", style="bold"))
            yield Label(Text("Durchsucht Dateinamen und Textdateien, auch in verschachtelten "
                             "Archiven. Enter startet die Suche, ↓ wechselt zu den Treffern.",
                             style="dim"))
            with Horizontal(id="searchrow"):
                yield Input(value=self._query, placeholder="Suchbegriff …", id="query")
                yield Checkbox("Groß/klein", self._case, id="case")
                yield Checkbox("Regex", self._regex, id="regex")
            yield Label("", id="searchstatus")
            yield OptionList(id="results")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#query", Input).focus()
        if self._query:
            self.start_search()

    def action_toggle(self, which: str) -> None:
        box = self.query_one(f"#{which}", Checkbox)
        box.value = not box.value

    @on(Checkbox.Changed)
    def _option_changed(self, _event) -> None:
        if self.query_one("#query", Input).value:
            self.start_search()

    @on(Input.Submitted, "#query")
    def _submit(self, event: Input.Submitted) -> None:
        event.stop()
        self.start_search()

    def on_key(self, event) -> None:
        if event.key == "down" and isinstance(self.focused, Input) and self.hits:
            event.stop()
            results = self.query_one(OptionList)
            results.focus()
            if results.highlighted is None:
                results.highlighted = 0

    def start_search(self) -> None:
        query = self.query_one("#query", Input).value
        case = self.query_one("#case", Checkbox).value
        regex = self.query_one("#regex", Checkbox).value
        self.app.search_state = (query, case, regex)
        results = self.query_one(OptionList)
        results.clear_options()
        self.hits = []
        if not query:
            self.set_status("")
            return
        try:
            matcher = make_matcher(query, regex, case)
        except ArchiveError as ex:
            self.set_status(str(ex), error=True)
            return
        self.set_status("Suche läuft …")
        self.run_worker(lambda: self._search(matcher), thread=True, exclusive=True,
                        group="search")

    def _search(self, matcher) -> None:
        worker = get_current_worker()
        batch: list[Hit] = []
        count = 0
        for hit in search_archive(self.root, matcher, cancelled=lambda: worker.is_cancelled):
            batch.append(hit)
            count += 1
            if len(batch) >= 100:
                self.app.call_from_thread(self._add_hits, batch, False)
                batch = []
            if count >= self.MAX_HITS:
                break
        if not worker.is_cancelled:
            self.app.call_from_thread(self._add_hits, batch, True)

    def _add_hits(self, hits: list[Hit], done: bool) -> None:
        self.hits.extend(hits)
        self.query_one(OptionList).add_options([Option(self.render_hit(h)) for h in hits])
        files = len({h.chain for h in self.hits})
        status = f"{plural(len(self.hits), 'Treffer', 'Treffer')} in {plural(files, 'Datei', 'Dateien')}"
        if not done:
            status += " … sucht weiter"
        elif len(self.hits) >= self.MAX_HITS:
            status += f" (bei {self.MAX_HITS} abgebrochen)"
        elif not self.hits:
            status = "Keine Treffer."
        self.set_status(status)

    def set_status(self, text: str, error: bool = False) -> None:
        self.query_one("#searchstatus", Label).update(
            Text(text, style="bold red" if error else "dim"))

    @staticmethod
    def render_hit(hit: Hit) -> Text:
        t = Text()
        for i, part in enumerate(hit.chain):
            if i:
                t.append(" › ", style="dim")
            t.append(part, style="magenta" if i < len(hit.chain) - 1 else "cyan")
        if hit.line is None:
            t.append("  (Dateiname)", style="dim")
            return t
        t.append(f":{hit.line + 1}", style="yellow")
        start = max(0, hit.col - 40)
        snippet = hit.text[start:hit.col + hit.length + 80].replace("\t", " ")
        t.append("  " + ("…" if start else ""))
        offset = len(t) + hit.col - start
        t.append(snippet)
        t.stylize("bold reverse", offset, offset + hit.length)
        return t

    @on(OptionList.OptionSelected, "#results")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.hits[event.option_index])

    def action_cancel(self) -> None:
        self.workers.cancel_group(self, "search")
        self.dismiss(None)


# --------------------------------------------------------------------------------------------
# Widgets
# --------------------------------------------------------------------------------------------

class FileList(DataTable):
    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        self.app.handle_drop(event.text)

    BINDINGS = [
        Binding("question_mark,f1", "app.show_help_panel", "Hilfe"),
        Binding("s,ctrl+f", "app.search", "Suchen"),
        Binding("space", "app.toggle_mark", "Markieren"),
        Binding("n", "app.new_file", "Neue Datei"),
        Binding("r,f2", "app.rename", "Umbenennen"),
        Binding("d,delete", "app.delete", "Löschen"),
        Binding("u,ctrl+z", "app.undo", "Rückgängig"),
        Binding("c", "app.review", "Änderungen"),
        Binding("v", "app.compare", "Vergleichen"),
        Binding("m", "app.compression", "Kompression"),
        Binding("o", "app.sort_next", "Sortierung"),
        Binding("a", "app.archive_info", "Archiv-Info"),
        Binding("t", "app.check", "Prüfen"),
        Binding("O", "app.sort_reverse", "Umkehren", show=False),
        Binding("i", "app.import", "Import"),
        Binding("x", "app.export", "Export"),
        Binding("R", "app.replace", "Ersetzen"),
        Binding("N", "app.new_dir", "Neuer Ordner"),
        Binding("e", "app.external_edit", "$EDITOR"),
        Binding("slash", "app.filter", "Filter"),
        Binding("ctrl+y", "app.redo", "Wiederholen", show=False),
        Binding("ctrl+a", "app.mark_all", "Alle markieren", show=False),
        Binding("escape", "app.clear_marks", "Markierung weg", show=False),
        Binding("right,l", "app.open_selected", "Öffnen", show=False),
        Binding("left,backspace,h", "app.go_up", "Hoch", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
        Binding("q", "app.quit", "Beenden", show=False),
    ]


class Editor(TextArea):
    BINDINGS = [Binding("escape", "app.focus_list", "Zur Liste"),
                Binding("ctrl+f", "app.find", "Suchen"),
                Binding("ctrl+h,ctrl+r", "app.find_replace", "Ersetzen"),
                Binding("f3", "app.find_next", show=False),
                Binding("shift+f3", "app.find_prev", show=False)]


class FindBar(Horizontal):
    """Suchleiste über dem Editor (Strg+F), mit Ersetzen-Feld (Strg+H)."""
    BINDINGS = [Binding("escape", "app.find_close", "Schließen"),
                Binding("down,f3", "app.find_next", "Nächster"),
                Binding("up,shift+f3", "app.find_prev", "Vorheriger"),
                Binding("ctrl+r", "app.replace_all", "Alle ersetzen")]

    def compose(self) -> ComposeResult:
        yield Input(placeholder="Suchen … (Großbuchstaben = genau)", id="find")
        yield Input(placeholder="Ersetzen durch … (Enter = einzeln)", id="replace")
        yield Label("", id="findcount")


class InfoScroll(VerticalScroll):
    BINDINGS = [Binding("escape", "app.focus_list", "Zur Liste")]


class FilterInput(Input):
    BINDINGS = [Binding("escape", "app.clear_filter", "Filter weg"),
                Binding("down", "app.focus_list", show=False)]


@dataclass
class Level:
    archive: Archive
    entry: str | None = None   # Name dieses Archivs im übergeordneten Archiv
    prefix: str = ""           # aktueller Ordner in diesem Archiv


@dataclass
class Buffer:
    archive: Archive
    name: str
    original: str
    encoding: str
    bom: bytes
    where: tuple[tuple[str, ...], str] = ((), "")   # Ort der Datei (Archivkette, Ordner)


@dataclass
class UndoStep:
    """Schnappschuss eines Archivs vor einer Änderung."""
    archive: Archive
    entries: dict[str, Entry]
    structure_dirty: bool
    label: str
    where: tuple[tuple[str, ...], str]
    comment: bytes = b""


def snapshot(arch: Archive, label: str, where) -> UndoStep:
    entries = {n: dataclasses.replace(e, info=copy.copy(e.info)) for n, e in arch.entries.items()}
    return UndoStep(arch, entries, arch.structure_dirty, label, where, arch.comment)


# --------------------------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------------------------

class ZipNavApp(App):
    TITLE = "zipnav"
    CSS = """
    #crumbs { height: 1; padding: 0 1; background: $boost; }
    #main { height: 1fr; }
    #left { width: 2fr; min-width: 30; border-right: tall $panel; }
    #right { width: 3fr; }
    #filter { display: none; }
    #filter.visible { display: block; }
    FileList { height: 1fr; }
    #fileinfo { height: 1; padding: 0 1; background: $boost; }
    #switch { height: 1fr; }
    FindBar { height: auto; display: none; }
    FindBar.visible { display: block; }
    FindBar #replace { display: none; }
    FindBar.replace #replace { display: block; }
    FindBar Input { width: 1fr; }
    #findcount { width: auto; min-width: 12; padding: 1 1; }
    #info { padding: 1 2; }
    InputScreen, ChoiceScreen, SaveScreen { align: center middle; }
    #saveprogress { margin: 1 0; }
    #checkprogress { margin: 1 0 0 0; }
    #checkprogress Bar { width: 1fr; }
    #problems { height: 1fr; margin-top: 1; }
    #saveprogress Bar { width: 1fr; }
    .dialog { width: 70; max-width: 95%; height: auto; border: thick $primary;
              background: $surface; padding: 1 2; }
    .dialog Label { width: 100%; }
    .buttons { height: auto; margin-top: 1; align-horizontal: right; }
    .buttons Button { margin-left: 1; }
    .picker { width: 90%; max-width: 130; height: 85%; }
    #tree { height: 1fr; margin-top: 1; }
    #searchrow { height: auto; margin-top: 1; }
    #searchrow Input { width: 1fr; }
    #searchrow Checkbox { width: auto; }
    #searchstatus { height: 1; margin: 1 0 0 1; }
    #results { height: 1fr; }
    .review { width: 95%; height: 90%; }
    InfoScreen, CommentScreen { align: center middle; }
    .info { width: 90; max-width: 95%; height: auto; max-height: 90%; }
    #infobox { height: auto; max-height: 30; margin-top: 1; }
    .comment { width: 90; max-width: 95%; height: 24; }
    #commenttext { height: 1fr; margin-top: 1; }
    #reviewbody { height: 1fr; margin-top: 1; }
    #changes { width: 2fr; }
    #cmpbody { height: 1fr; margin-top: 1; }
    #diffs { width: 2fr; }
    #cmpbox { width: 3fr; border-left: tall $panel; padding: 0 1; }
    #diffbox { width: 3fr; border-left: tall $panel; padding: 0 1; }
    """
    BINDINGS = [
        Binding("ctrl+s", "save", "Speichern", priority=True),
        Binding("ctrl+q", "quit", "Beenden", priority=True),
    ]

    def __init__(self, path: str, backup: bool = False, start: str | None = None,
                 compare_with: str | None = None):
        super().__init__()
        self.path = path
        self.backup = backup
        self.start = start
        self.compare_with = compare_with
        self.levels = [Level(Archive.open_path(path))]
        self.cur: Buffer | None = None
        self.shown: tuple[int, str | None] | None = None
        self.filter = ""
        self.last_dir: str | None = None
        self.search_state: tuple[str, bool, bool] = ("", False, False)
        self.find_origin: tuple[int, int] = (0, 0)
        self.class_shown: str | None = None
        self.javap_shown = False
        self.sort_mode, self.sort_desc = "name", False
        self.marks: set[str] = set()
        self.marks_ctx: tuple[int, str] | None = None
        self.undo_stack: list[UndoStep] = []
        self.redo_stack: list[UndoStep] = []

    # --- Bequemlichkeiten ---------------------------------------------------------------
    @property
    def root(self) -> Archive:
        return self.levels[0].archive

    @property
    def arch(self) -> Archive:
        return self.levels[-1].archive

    @property
    def prefix(self) -> str:
        return self.levels[-1].prefix

    @prefix.setter
    def prefix(self, value: str) -> None:
        self.levels[-1].prefix = value

    @property
    def table(self) -> FileList:
        return self.query_one(FileList)

    @property
    def editor(self) -> Editor:
        return self.query_one(Editor)

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="crumbs")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield FilterInput(placeholder="Filter …", id="filter")
                yield FileList(id="files", cursor_type="row")
            with Vertical(id="right"):
                yield Static(id="fileinfo")
                yield FindBar(id="findbar")
                with ContentSwitcher(initial="info", id="switch"):
                    yield Editor.code_editor("", id="editor")
                    with InfoScroll(id="info"):
                        yield Static(id="infotext")
        yield Footer()

    def on_mount(self) -> None:
        t = self.table
        self.refresh_list()
        t.focus()
        if self.root.zf is None:
            self.notify("Neues Archiv – es wird beim ersten Speichern angelegt.")
        if self.root.read_only:
            self.notify(f"Nur lesen: Archiv {self.root.read_only_reason}.", severity="warning")
        if self.start:
            found = resolve_start(self.root, self.start)
            if found is None:
                self.notify(f"„{self.start}“ gibt es im Archiv nicht.", severity="warning")
            else:
                self.open_location(*found)
        if self.compare_with:
            self.open_compare(self.compare_with)

    # --- Liste --------------------------------------------------------------------------
    def current_key(self) -> str | None:
        t = self.table
        if t.row_count == 0:
            return None
        return t.coordinate_to_cell_key(Coordinate(t.cursor_row, 0)).row_key.value

    def row_key_for(self, path: str) -> str | None:
        if not path.startswith(self.prefix):
            return None
        head, sep, _ = path[len(self.prefix):].partition("/")
        return self.prefix + head + "/" if sep else path

    def refresh_list(self, select: str | None = None, index: int | None = None,
                     force: bool = False) -> None:
        t = self.table
        old = self.current_key()
        old_row = t.cursor_row
        t.clear(columns=True)
        column, _label, _desc = SORTS[self.sort_mode]
        arrow = " ▼" if self.sort_desc else " ▲"
        t.add_column(" ", key="sel", width=1)
        t.add_column(" ", key="mark", width=1)
        for key, label in (("name", "Name"), ("size", "Größe"), ("packed", "Gepackt"),
                           ("date", "Geändert")):
            t.add_column(Text(label + (arrow if key == column else ""),
                              style="bold" if key == column else ""), key=key)
        arch, prefix = self.arch, self.prefix
        if self.marks_ctx != (id(arch), prefix):            # Markierungen gelten pro Ordner
            self.marks.clear()
            self.marks_ctx = (id(arch), prefix)
        mark = lambda dirty: Text("●" if dirty else " ", style="bold yellow")  # noqa: E731
        sel = lambda key: Text("✓" if key in self.marks else " ", style="bold green")  # noqa: E731
        if prefix or len(self.levels) > 1:
            t.add_row(sel(".."), mark(False), Text("..", style="bold"), Text(""), Text(""),
                      Text(""), key="..")
        dirs, dirty_dirs, files = arch.listdir(prefix)
        flt = self.filter.lower()
        dir_desc = self.sort_mode == "name" and self.sort_desc
        for d in sorted(dirs, key=str.lower, reverse=dir_desc):
            name = d[len(prefix):-1]
            if flt and flt not in name.lower():
                continue
            e = dirs[d]
            t.add_row(sel(d), mark(d in dirty_dirs), Text(name + "/", style="bold cyan"),
                      Text(entries_text(arch.count_under(d)), style="dim", justify="right"),
                      Text(""), Text(fmt_dt(e.info.date_time) if e else "", style="dim"), key=d)
        for path, e in sort_files(files, self.sort_mode, self.sort_desc):
            name = path[len(prefix):]
            if flt and flt not in name.lower():
                continue
            nested = e.child is not None or os.path.splitext(name)[1].lower() in ARCHIVE_EXTS
            t.add_row(sel(path), mark(e.dirty or (e.child is not None and e.child.dirty)),
                      Text(name + (" ⧉" if nested else ""), style="magenta" if nested else ""),
                      Text(human_size(e.size), justify="right"),
                      Text(packed_text(e), style="dim", justify="right"),
                      Text(fmt_dt(e.info.date_time), style="dim"), key=path)
        self.marks &= set(dirs) | {f for f, _e in files}     # weg sind weg
        self.update_crumbs()
        if t.row_count == 0:
            self.show_preview(None, force)
            return
        row = None
        for k in (select, old):
            if k is not None:
                try:
                    row = t.get_row_index(k)
                    break
                except Exception:
                    pass
        if row is None:
            row = min(index if index is not None else old_row, t.row_count - 1)
        t.move_cursor(row=max(row, 0), animate=False)
        self.show_preview(self.current_key(), force)

    def update_crumbs(self) -> None:
        parts: list[tuple[str, str]] = [(self.root.label, "bold magenta")]
        for lvl in self.levels[1:]:
            *dirs, last = lvl.entry.split("/")
            parts += [(p, "") for p in dirs] + [(last, "bold magenta")]
        parts += [(p, "bold cyan") for p in self.prefix.strip("/").split("/") if p]
        crumbs = Text()
        for i, (p, style) in enumerate(parts):
            if i:
                crumbs.append(" › ", style="dim")
            crumbs.append(p, style=style)
        if self.arch.read_only:
            crumbs.append("  [nur lesen]", style="bold red")
        if self.marks:
            crumbs.append(f"   ✓ {len(self.marks)} markiert (Esc hebt auf)", style="bold green")
        self.query_one("#crumbs", Static).update(crumbs)

    def mark_row(self, buf: Buffer) -> None:
        if buf.archive is self.arch:
            try:
                self.table.update_cell(buf.name, "mark", Text("●", style="bold yellow"))
            except Exception:
                pass

    @on(DataTable.RowHighlighted, "#files")
    def _row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row == self.table.cursor_row:     # veraltete Meldungen ignorieren
            self.show_preview(event.row_key.value)

    @on(DataTable.RowSelected, "#files")
    def _row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_open_selected()

    # --- Vorschau / Editor --------------------------------------------------------------
    def show_info(self, title: str, body: Text | str = "") -> None:
        self.query_one("#fileinfo", Static).update(Text(title, style="bold"))
        self.query_one("#infotext", Static).update(body if isinstance(body, Text) else Text(body))
        self.query_one(ContentSwitcher).current = "info"

    def show_preview(self, key: str | None, force: bool = False) -> None:
        ident = (id(self.arch), key)
        if not force and self.shown == ident:
            return
        self.commit_editor()
        self.shown, self.cur = ident, None
        self.class_shown, self.javap_shown = None, False
        self.query_one(FindBar).remove_class("visible")
        arch = self.arch
        if key is None:
            self.show_info("", "Leerer Ordner.\n\nn = neue Datei, N = neuer Ordner")
        elif key == "..":
            self.show_info("..", "Eine Ebene höher (← oder Backspace)")
        elif key.endswith("/"):
            self.show_info(key, f"Ordner, {entries_text(arch.count_under(key))}.\n\n"
                                "Enter oder → öffnet ihn.")
        else:
            self._preview_file(arch, key)
        self.update_status()

    def _preview_file(self, arch: Archive, key: str) -> None:
        e = arch.entries[key]
        meta = (f"Größe: {human_size(e.size)}\n"
                f"Komprimiert: {packed_text(e)}\n"
                f"Methode: {COMPRESSION_NAMES.get(e.info.compress_type, e.info.compress_type)}\n"
                f"Geändert: {fmt_dt(e.info.date_time)}\n")
        if e.src is not None and e.src.flag_bits & 0x1:
            self.show_info(key, meta + "\nVerschlüsselt – Inhalt kann nicht angezeigt werden.")
            return
        try:
            head = arch.head(key, 512)
            if is_zip_magic(head):
                self.show_info(key, meta + "\nZIP-Archiv – Enter oder → öffnet es wie einen Ordner.")
                return
            if e.size > MAX_EDIT_SIZE:
                self.show_info(key, meta + "\nZu groß für den eingebauten Editor – "
                                           "mit e im externen Editor öffnen.\n\n" + hexdump(head))
                return
            data = arch.read(key)
        except Exception as ex:
            self.show_info(key, meta + f"\nFehler beim Lesen: {ex}")
            return
        if looks_like_class(key, data[:8]):
            try:
                cf = parse_class(data)
            except Exception:
                cf = None
            if cf is not None:
                body = render_class(cf)
                body.append("\n" + ("Enter: Bytecode mit javap anzeigen" if shutil.which("javap")
                                     else "Für den Bytecode wird javap (aus einem JDK) gebraucht."),
                            style="dim italic")
                self.show_info(key, body)
                self.class_shown = key
                return
        decoded = decode_text(data)
        if decoded is None:
            self.show_info(key, meta + "\nBinärdatei – mit e im externen Editor öffnen.\n\n"
                           + hexdump(data[:512]))
            return
        text, enc, bom = decoded
        self.cur = Buffer(arch, key, text, enc, bom, self.location())
        ed = self.editor
        ed.load_text(text)
        lang = LANGUAGES.get(os.path.splitext(key)[1].lower())
        ed.language = lang if lang in ed.available_languages else None
        ed.read_only = arch.read_only
        ed.move_cursor((0, 0))
        self.query_one(ContentSwitcher).current = "editor"

    def buffer_dirty(self) -> bool:
        return self.cur is not None and self.editor.text != self.cur.original

    def update_status(self) -> None:
        dirty = self.root.dirty or self.buffer_dirty()
        self.sub_title = self.path + ("  ● ungespeichert" if dirty else "")
        c = self.cur
        if c is None:
            return
        e = c.archive.entries.get(c.name)
        changed = self.buffer_dirty() or (e is not None and e.dirty)
        nl = "CRLF" if "\r\n" in c.original else "LF"
        info = Text()
        if changed:
            info.append("● ", style="bold yellow")
        info.append(c.name, style="bold")
        method = COMPRESSION_NAMES.get(e.info.compress_type, "?") if e is not None else "?"
        info.append(f"   {c.encoding}{' + BOM' if c.bom else ''} · {nl} · {method}", style="dim")
        if c.archive.read_only:
            info.append("   [nur lesen]", style="bold red")
        self.query_one("#fileinfo", Static).update(info)

    @on(TextArea.Changed, "#editor")
    def _editor_changed(self, _event) -> None:
        self.update_status()

    def commit_editor(self) -> None:
        """Übernimmt den Editorinhalt ins Archiv im Speicher (noch nicht auf die Platte)."""
        c = self.cur
        if c is None or c.archive.read_only:
            return
        text = self.editor.text
        if text == c.original:
            return
        try:
            data = c.bom + text.encode(c.encoding)
        except UnicodeEncodeError:
            self.notify(f"„{basename(c.name)}“ enthält Zeichen, die es in {c.encoding} nicht gibt "
                        "– die Datei wird als UTF-8 gespeichert.", severity="warning")
            c.encoding, c.bom = "utf-8", b""
            data = text.encode("utf-8")
        self.record(f"Bearbeitung von „{basename(c.name)}“", c.archive, c.where)
        c.archive.set_data(c.name, data)
        c.original = text
        self.mark_row(c)

    # --- Navigation ---------------------------------------------------------------------
    def action_focus_list(self) -> None:
        self.table.focus()

    def action_open_selected(self) -> None:
        key = self.current_key()
        if key is None:
            return
        if key == "..":
            self.action_go_up()
            return
        if key.endswith("/"):
            self.reset_filter()
            self.prefix = key
            self.refresh_list(index=1)      # erster Eintrag unter „..“
            return
        arch = self.arch
        e = arch.entries[key]
        if e.child is None:
            try:
                if is_zip_magic(arch.head(key, 4)):
                    e.child = Archive.from_bytes(arch.read(key), basename(key))
            except Exception as ex:
                self.notify(f"Konnte „{basename(key)}“ nicht als Archiv öffnen: {ex}",
                            severity="error")
        if e.child is not None:
            self.reset_filter()
            self.levels.append(Level(e.child, entry=key))
            self.refresh_list(index=1)
            if e.child.read_only:
                self.notify(f"Nur lesen: Archiv {e.child.read_only_reason}.", severity="warning")
            return
        if self.class_shown == key:
            if self.javap_shown:
                self.show_preview(key, force=True)
            else:
                self.show_javap(key)
            return
        if self.query_one(ContentSwitcher).current == "editor":
            self.editor.focus()

    def show_javap(self, key: str) -> None:
        javap = shutil.which("javap")
        if not javap:
            self.notify("javap nicht gefunden – dafür wird ein JDK gebraucht.", severity="warning")
            return
        try:
            data = self.arch.read(key)
        except Exception as ex:
            self.notify(f"Fehler beim Lesen: {ex}", severity="error")
            return
        ident = self.shown
        self.query_one("#infotext", Static).update(Text("javap -c -p läuft …", style="dim"))

        def work() -> None:
            with tempfile.TemporaryDirectory(prefix="zipnav-") as tmp:
                path = os.path.join(tmp, basename(key))
                with open(path, "wb") as f:
                    f.write(data)
                try:
                    r = subprocess.run([javap, "-c", "-p", path], capture_output=True,
                                       text=True, timeout=60)
                    out = r.stdout if r.returncode == 0 else (r.stderr or r.stdout)
                except Exception as ex:
                    out = f"javap fehlgeschlagen: {ex}"
            self.call_from_thread(self._javap_done, ident, key, out)

        self.run_worker(work, thread=True, exclusive=True, group="javap")

    def _javap_done(self, ident, key: str, out: str) -> None:
        if self.shown != ident:
            return
        self.show_info(key, Text(out))
        self.javap_shown = True
        info = self.query_one("#info", InfoScroll)
        info.scroll_home(animate=False)
        info.focus()

    def action_go_up(self) -> None:
        self.reset_filter()
        if self.prefix:
            old = self.prefix
            self.prefix = parent_prefix(old)
            self.refresh_list(select=old)
        elif len(self.levels) > 1:
            lvl = self.levels.pop()
            self.refresh_list(select=lvl.entry)

    def open_location(self, chain: tuple[str, ...], line: int | None = None, col: int = 0,
                      length: int = 0) -> bool:
        """Springt zu einem Eintrag; chain führt durch verschachtelte Archive."""
        self.commit_editor()
        self.reset_filter()
        del self.levels[1:]
        try:
            for name in chain[:-1]:
                lvl = self.levels[-1]
                e = lvl.archive.entries[name]
                if e.child is None:
                    e.child = Archive.from_bytes(lvl.archive.read(name), basename(name))
                lvl.prefix = dir_of(name)
                self.levels.append(Level(e.child, entry=name))
            target = chain[-1]
            if target and not target.endswith("/") and target not in self.arch.entries:
                raise KeyError(target)
        except Exception as ex:
            self.notify(f"„{'/'.join(chain)}“ nicht gefunden ({ex}).", severity="error")
            self.refresh_list()
            return False
        if not target or target.endswith("/"):
            self.prefix = target
            self.refresh_list(index=1)
            return True
        self.prefix = dir_of(target)
        self.refresh_list(select=target)
        if line is not None and self.cur is not None and self.cur.name == target:
            ed = self.editor
            line = min(line, ed.document.line_count - 1)
            ed.focus()
            col = min(col, len(ed.document.get_line(line)))
            ed.selection = Selection((line, col), (line, col + length))
            ed.scroll_cursor_visible(center=True)
        return True

    def action_search(self) -> None:
        self.commit_editor()
        query, case, regex = self.search_state

        def done(hit: Hit | None) -> None:
            if hit is not None:
                self.open_location(hit.chain, hit.line, hit.col, hit.length)

        self.push_screen(SearchScreen(self.root, query, case, regex), done)

    # --- Archiv-Info -------------------------------------------------------------------
    def action_archive_info(self) -> None:
        self.commit_editor()
        level_chain = tuple(lvl.entry for lvl in self.levels[1:])
        label = " › ".join((self.root.label,) + level_chain)
        if len(self.levels) == 1:
            disk = os.path.getsize(self.path) if os.path.exists(self.path) else None
        else:
            parent = self.levels[-2].archive
            disk = packed_size(parent.entries[self.levels[-1].entry])
        self.push_screen(InfoScreen(self.arch, label, disk))

    def change_comment(self, arch: Archive, text: str) -> None:
        where = self.location() if arch is self.arch else ((), "")
        self.record("Archivkommentar", arch, where)
        try:
            arch.set_comment(text)
        except ArchiveError:
            self.drop_failed_record()
            raise
        self.refresh_list()
        self.update_status()

    # --- Archiv prüfen -----------------------------------------------------------------
    def action_check(self) -> None:
        self.commit_editor()
        if self.root.zf is None:
            self.notify("Das Archiv gibt es noch nicht auf der Platte.")
            return

        def done(chain: tuple[str, ...] | None) -> None:
            if chain:
                self.open_location(chain)

        self.push_screen(CheckScreen(self.root, self.root.label), done)

    # --- Sortierung --------------------------------------------------------------------
    def set_sort(self, mode: str, desc: bool | None = None) -> None:
        self.sort_mode = mode
        self.sort_desc = SORTS[mode][2] if desc is None else desc
        self.refresh_list()
        order = "absteigend" if self.sort_desc else "aufsteigend"
        self.notify(f"Sortiert nach {SORTS[mode][1]}, {order}.", timeout=2)

    def action_sort_next(self) -> None:
        i = SORT_ORDER.index(self.sort_mode)
        self.set_sort(SORT_ORDER[(i + 1) % len(SORT_ORDER)])

    def action_sort_reverse(self) -> None:
        self.set_sort(self.sort_mode, not self.sort_desc)

    @on(DataTable.HeaderSelected, "#files")
    def _header_selected(self, event: DataTable.HeaderSelected) -> None:
        mode = {"name": "name", "size": "size", "packed": "saving",
                "date": "date"}.get(event.column_key.value)
        if mode is None:
            return
        if mode == self.sort_mode:
            self.set_sort(mode, not self.sort_desc)
        else:
            self.set_sort(mode)

    # --- Mehrfachauswahl ---------------------------------------------------------------
    def selected_keys(self) -> list[str]:
        """Markierte Einträge, sonst der Eintrag unter dem Cursor."""
        if self.marks:
            return sorted(self.marks, key=str.lower)
        key = self.current_key()
        return [] if key in (None, "..") else [key]

    def _set_mark(self, key: str, on: bool) -> None:
        (self.marks.add if on else self.marks.discard)(key)
        try:
            self.table.update_cell(key, "sel", Text("✓" if on else " ", style="bold green"))
        except Exception:
            pass

    def action_toggle_mark(self) -> None:
        key = self.current_key()
        if key in (None, ".."):
            return
        self._set_mark(key, key not in self.marks)
        self.table.action_cursor_down()
        self.update_crumbs()

    def action_mark_all(self) -> None:
        t = self.table
        keys = [t.coordinate_to_cell_key(Coordinate(r, 0)).row_key.value for r in range(t.row_count)]
        keys = [k for k in keys if k != ".."]
        on = not set(keys) <= self.marks
        for k in keys:
            self._set_mark(k, on)
        self.update_crumbs()

    def action_clear_marks(self) -> None:
        for k in list(self.marks):
            self._set_mark(k, False)
        self.update_crumbs()

    # --- Kompression -------------------------------------------------------------------
    def action_compression(self) -> None:
        keys = self.selected_keys()
        if not keys or not self.writable():
            return
        arch = self.arch
        files = [n for key in keys
                 for n in ([m for m in arch.entries if m.startswith(key)] if key.endswith("/")
                           else [key]) if not arch.entries[n].is_dir]
        if not files:
            self.notify("Keine Dateien ausgewählt.")
            return
        counts: dict[str, int] = {}
        for n in files:
            method = COMPRESSION_NAMES.get(arch.entries[n].info.compress_type, "?")
            counts[method] = counts.get(method, 0) + 1
        now = ", ".join(f"{m} {n}×" for m, n in counts.items()) if len(files) > 1 else \
            next(iter(counts))
        what = f"„{basename(files[0])}“" if len(files) == 1 else plural(len(files), "Datei", "Dateien")

        def done(choice: str | None) -> None:
            if choice not in ("stored", "deflate"):
                return
            method = zipfile.ZIP_STORED if choice == "stored" else zipfile.ZIP_DEFLATED
            self.commit_editor()
            self.record(f"Kompression von {what}")
            changed = arch.set_compression(files, method)
            if not changed:
                self.drop_failed_record()
                self.notify("Nichts zu ändern – die Kompression ist schon so.")
                return
            self.marks.clear()
            self.refresh_list(force=True)
            self.update_status()
            self.notify(f"{plural(changed, 'Datei', 'Dateien')} auf „"
                        f"{COMPRESSION_NAMES[method]}“ umgestellt.")

        self.push_screen(ChoiceScreen(
            f"Kompression für {what} (jetzt: {now}).\n„Gespeichert“ ist unkomprimiert, "
            "z. B. für mimetype in epub- oder ODF-Dateien.",
            [("stored", "Gespeichert", "primary", "g"), ("deflate", "Deflate", "primary", "d"),
             ("cancel", "Abbrechen", "default", "n")]), done)

    # --- Archive vergleichen -----------------------------------------------------------
    def action_compare(self) -> None:
        self.commit_editor()
        self.push_screen(PathScreen("Vergleichen mit …",
                                    f"Archiv auf der Platte wählen. Es wird mit „{self.arch.label}“ "
                                    "verglichen, so wie es gerade ist, also mit ungespeicherten "
                                    "Änderungen.", self.start_dir()),
                         lambda p: p and self.open_compare(p))

    def open_compare(self, other: str) -> None:
        if not os.path.isfile(other):
            self.notify(f"„{other}“ ist keine Datei.", severity="error")
            return
        self.last_dir = os.path.dirname(os.path.abspath(other))
        level_chain = tuple(lvl.entry for lvl in self.levels[1:])
        a_label = " › ".join((self.root.label,) + level_chain)

        def done(chain: tuple[str, ...] | None) -> None:
            if chain:
                self.open_location(level_chain + chain)

        self.push_screen(CompareScreen(self.arch, a_label, os.path.abspath(other)), done)

    # --- Rückgängig / Wiederholen ------------------------------------------------------
    def location(self) -> tuple[tuple[str, ...], str]:
        return tuple(lvl.entry for lvl in self.levels[1:]), self.prefix

    def record(self, label: str, arch: Archive | None = None, where=None) -> None:
        """Merkt sich den Zustand eines Archivs vor einer Änderung."""
        arch = arch or self.arch
        if arch.read_only:
            return
        if where is None:
            where = self.location() if arch is self.arch else ((), "")
        self.undo_stack.append(snapshot(arch, label, where))
        del self.undo_stack[:-200]
        self.redo_stack.clear()

    def drop_failed_record(self) -> None:
        if self.undo_stack:
            self.undo_stack.pop()

    def _restore(self, source: list[UndoStep], target: list[UndoStep], done: str,
                 empty: str) -> None:
        self.commit_editor()             # offene Bearbeitung zählt als eigener Schritt
        if not source:
            self.notify(empty)
            return
        step = source.pop()
        target.append(snapshot(step.archive, step.label, step.where))
        step.archive.entries = step.entries
        step.archive.structure_dirty = step.structure_dirty
        step.archive.comment = step.comment
        self.cur, self.shown = None, None
        chain, prefix = step.where
        if not self.open_location(chain + (prefix,)):
            del self.levels[1:]
            self.prefix = ""
            self.refresh_list(force=True)
        self.update_status()
        self.notify(f"{done}: {step.label}")

    def action_undo(self) -> None:
        self._restore(self.undo_stack, self.redo_stack, "Rückgängig", "Nichts rückgängig zu machen.")

    def action_redo(self) -> None:
        self._restore(self.redo_stack, self.undo_stack, "Wiederholt", "Nichts zu wiederholen.")

    # --- Suchen und Ersetzen im Editor -------------------------------------------------
    def editor_active(self) -> bool:
        return self.cur is not None and self.query_one(ContentSwitcher).current == "editor"

    def action_find(self, replace: bool = False) -> None:
        if not self.editor_active():
            return
        if replace and self.cur.archive.read_only:
            self.notify("Nur lesen – Ersetzen ist hier nicht möglich.", severity="error")
            replace = False
        bar = self.query_one(FindBar)
        bar.add_class("visible")
        bar.set_class(replace, "replace")
        find = self.query_one("#find", Input)
        selected = self.editor.selected_text
        sel = self.editor.selection
        self.find_origin = min(sel.start, sel.end)
        if selected and "\n" not in selected:
            find.value = selected
        find.focus()
        self.goto_match(include_current=True)

    def action_find_replace(self) -> None:
        self.action_find(replace=True)

    def action_find_close(self) -> None:
        self.query_one(FindBar).remove_class("visible")
        if self.editor_active():
            self.editor.focus()

    def find_pattern(self) -> re.Pattern | None:
        query = self.query_one("#find", Input).value
        if not query:
            return None
        flags = 0 if any(ch.isupper() for ch in query) else re.IGNORECASE   # „smartcase“
        return re.compile(re.escape(query), flags)

    def find_matches(self) -> list[tuple[int, int, int]]:
        pattern = self.find_pattern()
        if pattern is None:
            return []
        return [(i, m.start(), m.end() - m.start())
                for i, line in enumerate(self.editor.document.lines)
                for m in pattern.finditer(line)]

    def goto_match(self, forward: bool = True, include_current: bool = False,
                   origin: tuple[int, int] | None = None) -> bool:
        if not self.editor_active():
            return False
        count = self.query_one("#findcount", Label)
        matches = self.find_matches()
        if not matches:
            has_query = bool(self.query_one("#find", Input).value)
            count.update(Text("keine Treffer" if has_query else "", style="red"))
            return False
        ed = self.editor
        if origin is None:
            sel = ed.selection
            origin = self.find_origin if include_current else min(sel.start, sel.end)
        if forward:
            idx = next((i for i, (l, c, _n) in enumerate(matches)
                        if (l, c) > origin or (include_current and (l, c) == origin)), 0)
        else:
            idx = next((i for i in range(len(matches) - 1, -1, -1)
                        if matches[i][:2] < origin), len(matches) - 1)
        line, col, length = matches[idx]
        ed.selection = Selection((line, col), (line, col + length))
        ed.scroll_cursor_visible(center=True)
        count.update(Text(f"{idx + 1}/{len(matches)}"))
        return True

    @on(Input.Changed, "#find")
    def _find_changed(self, _event) -> None:
        self.goto_match(include_current=True)

    @on(Input.Submitted, "#find")
    def _find_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_find_next()

    def action_find_next(self) -> None:
        if not self.query_one("#find", Input).value:
            self.action_find()
            return
        if self.goto_match(forward=True):
            self.find_origin = min(self.editor.selection.start, self.editor.selection.end)

    def action_find_prev(self) -> None:
        if not self.query_one("#find", Input).value:
            self.action_find()
            return
        if self.goto_match(forward=False):
            self.find_origin = min(self.editor.selection.start, self.editor.selection.end)

    @on(Input.Submitted, "#replace")
    def _replace_one(self, event: Input.Submitted) -> None:
        """Enter im Ersetzen-Feld: markierten Treffer ersetzen, dann zum nächsten."""
        event.stop()
        if not self.editor_active() or self.cur.archive.read_only:
            return
        ed = self.editor
        start, end = sorted((ed.selection.start, ed.selection.end))
        current = (start[0], start[1], end[1] - start[1]) if start[0] == end[0] else None
        if current in self.find_matches():
            result = ed.replace(event.value, start, end)
            self.find_origin = result.end_location
            self.goto_match(include_current=True)
        else:
            self.action_find_next()

    def action_replace_all(self) -> None:
        if not self.editor_active() or self.cur.archive.read_only:
            return
        if not self.query_one(FindBar).has_class("replace"):
            return
        pattern = self.find_pattern()
        if pattern is None:
            return
        replacement = self.query_one("#replace", Input).value
        ed = self.editor
        lines = ed.document.lines
        total = sum(len(pattern.findall(line)) for line in lines)
        if not total:
            self.notify("Keine Treffer.")
            return
        cursor = ed.cursor_location
        ed.replace("\n".join(pattern.sub(lambda _m: replacement, line) for line in lines),
                   (0, 0), ed.document.end)       # ein Schritt, mit Strg+Z rückgängig
        row = min(cursor[0], ed.document.line_count - 1)
        ed.move_cursor((row, min(cursor[1], len(ed.document.get_line(row)))))
        self.goto_match(include_current=True, origin=ed.cursor_location)
        self.notify(f"{plural(total, 'Treffer', 'Treffer')} ersetzt.")

    # --- Filter -------------------------------------------------------------------------
    def action_filter(self) -> None:
        inp = self.query_one("#filter", FilterInput)
        inp.add_class("visible")
        inp.focus()

    def reset_filter(self) -> None:
        self.filter = ""
        inp = self.query_one("#filter", FilterInput)
        inp.value = ""
        inp.remove_class("visible")

    def action_clear_filter(self) -> None:
        self.reset_filter()
        self.refresh_list()
        self.table.focus()

    @on(Input.Changed, "#filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        if event.value != self.filter:
            self.filter = event.value
            self.refresh_list(index=0)

    @on(Input.Submitted, "#filter")
    def _filter_submitted(self, _event) -> None:
        self.table.focus()

    # --- Änderungen an der Struktur -----------------------------------------------------
    def writable(self) -> bool:
        if self.arch.read_only:
            self.notify(f"Schreibgeschützt: Archiv {self.arch.read_only_reason}.", severity="error")
            return False
        return True

    def action_new_file(self) -> None:
        if self.writable():
            self.push_screen(InputScreen("Neue Datei", f"Name (relativ zu /{self.prefix}):"),
                             lambda name: self._create(name, False))

    def action_new_dir(self) -> None:
        if self.writable():
            self.push_screen(InputScreen("Neuer Ordner", f"Name (relativ zu /{self.prefix}):"),
                             lambda name: self._create(name, True))

    def _create(self, name: str | None, is_dir: bool) -> None:
        if not name:
            return
        try:
            path = resolve(self.prefix, name)
            self.record(f"Neu: „{basename(path)}“")
            if is_dir:
                self.arch.add_dir(path)
            else:
                self.arch.add_file(path)
        except ArchiveError as ex:
            self.drop_failed_record()
            self.notify(str(ex), severity="error")
            return
        self.reset_filter()
        self.refresh_list(select=self.row_key_for(path + ("/" if is_dir else "")))
        if not is_dir and self.cur is not None and self.cur.name == path:
            self.editor.focus()

    def action_rename(self) -> None:
        if len(self.marks) > 1:
            self.move_marked()
            return
        key = self.current_key()
        if key in (None, "..") or not self.writable():
            return

        def done(name: str | None) -> None:
            if not name or name == basename(key):
                return
            self.commit_editor()
            self.record(f"Umbenennen von „{basename(key)}“")
            try:
                new = self.arch.rename(key, resolve(self.prefix, name))
            except ArchiveError as ex:
                self.drop_failed_record()
                self.notify(str(ex), severity="error")
                return
            self.cur, self.shown = None, None
            self.refresh_list(select=self.row_key_for(new), index=self.table.cursor_row)

        self.push_screen(InputScreen("Umbenennen / Verschieben",
                                     "Neuer Name (mit / verschieben, führendes / = Archivwurzel):",
                                     basename(key)), done)

    def move_marked(self) -> None:
        if not self.writable():
            return
        keys = self.selected_keys()

        def done(name: str | None) -> None:
            if not name:
                return
            try:
                target = "" if name.strip() == "/" else resolve(self.prefix, name) + "/"
            except ArchiveError as ex:
                self.notify(str(ex), severity="error")
                return
            moves = [(k, target + basename(k) + ("/" if k.endswith("/") else "")) for k in keys]
            moves = [(k, n) for k, n in moves if k != n]
            for k, n in moves:
                if n.startswith(k):
                    self.notify(f"„{basename(k)}“ kann nicht in sich selbst verschoben werden.",
                                severity="error")
                    return
                if self.arch.path_exists(n):
                    self.notify(f"„{n}“ existiert bereits.", severity="error")
                    return
            if not moves:
                return
            self.commit_editor()
            self.record(f"Verschieben ({plural(len(moves), 'Eintrag', 'Einträge')})")
            try:
                for k, n in moves:
                    self.arch.rename(k, n)
            except ArchiveError as ex:                  # alles oder nichts
                step = self.undo_stack.pop()
                self.arch.entries, self.arch.structure_dirty = step.entries, step.structure_dirty
                self.notify(str(ex), severity="error")
                return
            self.marks.clear()
            self.cur, self.shown = None, None
            self.refresh_list(index=self.table.cursor_row)
            self.notify(f"{plural(len(moves), 'Eintrag', 'Einträge')} nach /{target} verschoben.")

        self.push_screen(InputScreen(f"{plural(len(keys), 'Eintrag', 'Einträge')} verschieben",
                                     f"Zielordner (relativ zu /{self.prefix}, „/“ = Archivwurzel; "
                                     "wird bei Bedarf angelegt):"), done)

    def action_delete(self) -> None:
        keys = self.selected_keys()
        if not keys or not self.writable():
            return
        row = self.table.cursor_row
        key = keys[0]
        if len(keys) > 1:
            question = f"{plural(len(keys), 'markierten Eintrag', 'markierte Einträge')} löschen?"
            label = f"Löschen ({plural(len(keys), 'Eintrag', 'Einträge')})"
        elif key.endswith("/"):
            question = f"Ordner „{basename(key)}“ ({entries_text(self.arch.count_under(key))}) löschen?"
            label = f"Löschen von „{basename(key)}“"
        else:
            question = f"„{basename(key)}“ löschen?"
            label = f"Löschen von „{basename(key)}“"

        def done(choice: str | None) -> None:
            if choice != "yes":
                return
            if self.cur is not None and self.cur.archive is self.arch and \
                    any(self.cur.name == k or self.cur.name.startswith(k) for k in keys):
                self.cur = None
            self.shown = None
            self.record(label)
            for k in keys:
                if self.arch.path_exists(k):
                    self.arch.delete(k)
            self.marks.clear()
            self.refresh_list(index=row)

        self.push_screen(ChoiceScreen(question, [("yes", "Löschen", "error", "j"),
                                                 ("no", "Abbrechen", "default", "n")]), done)

    # --- Austausch mit der Platte -------------------------------------------------------
    def start_dir(self) -> str:
        return self.last_dir or os.path.dirname(os.path.realpath(self.path))

    def action_import(self) -> None:
        if self.writable():
            self.push_screen(PathScreen("Importieren",
                                        f"Datei oder Ordner von der Platte nach /{self.prefix} holen.",
                                        self.start_dir()),
                             lambda p: p and self.import_paths([p]))

    def import_paths(self, paths: list[str]) -> None:
        arch = self.arch
        try:
            files, dirs = build_import_plan(arch, self.prefix, paths)
        except (ArchiveError, OSError) as ex:
            self.notify(str(ex), severity="error")
            return
        if not files and not dirs:
            self.notify("Nichts zu importieren.")
            return
        self.last_dir = os.path.dirname(paths[0].rstrip(os.sep))
        conflicts = [t for t, _ in files if t in arch.entries]

        def go(choice: str | None = "yes") -> None:
            if choice != "yes":
                return
            self.commit_editor()
            self.record(f"Import ({plural(len(files), 'Datei', 'Dateien')})", arch)
            try:
                apply_import(arch, files, dirs)
            except (ArchiveError, OSError) as ex:
                self.notify(f"Import fehlgeschlagen: {ex}", severity="error")
                return
            first = files[0][0] if files else dirs[0]
            self.reset_filter()
            self.refresh_list(select=self.row_key_for(first), force=True)
            msg = plural(len(files), "Datei", "Dateien") + " importiert"
            if conflicts:
                msg += f", davon {len(conflicts)} ersetzt"
            self.notify(msg + ".")

        if conflicts:
            self.push_screen(ChoiceScreen(
                f"{plural(len(conflicts), 'Datei gibt', 'Dateien gibt')} es schon im Archiv "
                f"(z. B. „{basename(conflicts[0])}“). Ersetzen?",
                [("yes", "Ersetzen", "warning", "j"), ("no", "Abbrechen", "default", "n")]), go)
        else:
            go()

    def handle_drop(self, text: str) -> None:
        """Drag & Drop: Terminals fügen gezogene Dateien als Pfade ein."""
        paths = parse_dropped(text)
        if not paths:
            self.notify("Der eingefügte Text ist kein vorhandener Pfad.", severity="warning")
            return
        if not self.writable():
            return
        names = "\n".join("  " + os.path.basename(p.rstrip(os.sep)) +
                          ("/" if os.path.isdir(p) else "") for p in paths[:8])
        if len(paths) > 8:
            names += f"\n  … und {len(paths) - 8} weitere"
        self.push_screen(ChoiceScreen(f"Nach /{self.prefix} importieren?\n{names}",
                                      [("yes", "Importieren", "primary", "j"),
                                       ("no", "Abbrechen", "default", "n")]),
                         lambda c: c == "yes" and self.import_paths(paths))

    def action_replace(self) -> None:
        key = self.current_key()
        if key in (None, "..") or key.endswith("/") or not self.writable():
            return

        def done(p: str | None) -> None:
            if not p:
                return
            if not os.path.isfile(p):
                self.notify("Bitte eine Datei wählen.", severity="error")
                return
            try:
                with open(p, "rb") as f:
                    data = f.read()
            except OSError as ex:
                self.notify(str(ex), severity="error")
                return
            self.last_dir = os.path.dirname(p)
            self.commit_editor()
            self.cur = None
            self.record(f"Ersetzen von „{basename(key)}“")
            self.arch.set_data(key, data)
            self.refresh_list(select=key, force=True)
            self.notify(f"„{basename(key)}“ ersetzt ({human_size(len(data))}).")

        self.push_screen(PathScreen(f"„{basename(key)}“ ersetzen",
                                    "Datei von der Platte wählen; ihr Inhalt ersetzt den Eintrag.",
                                    self.start_dir()), done)

    def action_export(self) -> None:
        keys = self.selected_keys()
        if not keys:
            return

        def done(dest: str | None) -> None:
            if not dest:
                return
            self.commit_editor()
            self.last_dir = dest
            plan, skipped = [], 0
            for key in keys:
                pairs, skip = export_targets(self.arch, key, dest)
                plan.append((key, pairs))
                skipped += skip
            existing = [t for _key, pairs in plan for n, t in pairs
                        if not self.arch.entries[n].is_dir and os.path.lexists(t)]

            def go(choice: str | None = "yes") -> None:
                if choice != "yes":
                    return
                try:
                    n = sum(write_export(self.arch, pairs, key, dest) for key, pairs in plan)
                except Exception as ex:
                    self.notify(f"Export fehlgeschlagen: {ex}", severity="error")
                    return
                msg = f"{plural(n, 'Datei', 'Dateien')} nach {dest} exportiert."
                if skipped:
                    msg += f" {skipped} mit unsicherem Pfad übersprungen."
                self.notify(msg, severity="warning" if skipped else "information")

            if existing:
                self.push_screen(ChoiceScreen(
                    f"{plural(len(existing), 'Datei gibt', 'Dateien gibt')} es in {dest} schon. "
                    "Überschreiben?",
                    [("yes", "Überschreiben", "warning", "j"), ("no", "Abbrechen", "default", "n")]),
                    go)
            else:
                go()

        what = f"„{basename(keys[0])}“" if len(keys) == 1 else \
            plural(len(keys), "markierten Eintrag", "markierte Einträge")
        self.push_screen(PathScreen(f"{what} exportieren",
                                    "Zielordner wählen (wird bei Bedarf angelegt).",
                                    self.start_dir(), dirs_only=True), done)

    def action_external_edit(self) -> None:
        key = self.current_key()
        if key in (None, "..") or key.endswith("/") or not self.writable():
            return
        self.commit_editor()
        arch = self.arch
        try:
            data = arch.read(key)
        except Exception as ex:
            self.notify(f"Fehler beim Lesen: {ex}", severity="error")
            return
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        tmpdir = tempfile.mkdtemp(prefix="zipnav-")
        path = os.path.join(tmpdir, basename(key))
        try:
            with open(path, "wb") as f:
                f.write(data)
            try:
                with self.suspend():
                    subprocess.run(shlex.split(editor) + [path])
            except Exception as ex:
                self.notify(f"Editor „{editor}“ konnte nicht gestartet werden: {ex}",
                            severity="error")
                return
            with open(path, "rb") as f:
                new = f.read()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if new != data:
            self.record(f"Externe Bearbeitung von „{basename(key)}“", arch)
            arch.set_data(key, new)
            self.refresh_list(select=key, force=True)
            self.notify(f"„{basename(key)}“ übernommen.")

    # --- Speichern / Beenden ------------------------------------------------------------
    def action_save(self) -> None:
        """Strg+S: zeigt die Änderungen; ein zweites Strg+S (oder s) speichert."""
        if isinstance(self.screen, ReviewScreen):
            self.screen.action_save()
            return
        if isinstance(self.screen, CommentScreen):
            self.screen.action_apply()
            return
        if len(self.screen_stack) > 1:          # in anderen Dialogen ignorieren
            return
        self.action_review()

    def action_review(self) -> None:
        self.commit_editor()
        if not self.root.dirty:
            self.notify("Keine Änderungen.")
            return
        if self.root.read_only:
            self.notify(f"Kann nicht speichern: Archiv {self.root.read_only_reason}.",
                        severity="error")
            return
        changes = collect_changes(self.root)
        self.push_screen(ReviewScreen(changes, self.path),
                         lambda ok: ok and self.save_now())

    def save_now(self, then_exit: bool = False) -> None:
        """Speichert im Hintergrund mit Fortschrittsdialog; der Dialog sperrt alle Eingaben."""
        self.commit_editor()
        root = self.root
        if root.read_only:
            self.notify(f"Kann nicht speichern: Archiv {root.read_only_reason}.", severity="error")
            return
        if not root.dirty:
            self.notify("Keine Änderungen.")
            if then_exit:
                self.exit()
            return
        screen = SaveScreen(self.path)
        self.push_screen(screen)
        last = [0.0]

        def progress(phase: str, done: int, total: int, name: str) -> None:
            now = time.monotonic()
            if now - last[0] >= 0.05 or done >= total:     # nicht öfter als 20-mal pro Sekunde
                last[0] = now
                self.call_from_thread(screen.show_progress, phase, done, total, name)

        def work() -> None:
            error: Exception | None = None
            try:
                root.save(self.path, self.backup, progress, screen.cancel_event.is_set)
            except Exception as ex:
                error = ex
            self.call_from_thread(self._save_finished, screen, error, then_exit)

        self.run_worker(work, thread=True, exclusive=True, group="save")

    def _save_finished(self, screen: SaveScreen, error: Exception | None, then_exit: bool) -> None:
        screen.dismiss()
        if isinstance(error, SaveCancelled):
            self.notify("Speichern abgebrochen – die Datei auf der Platte ist unverändert.",
                        severity="warning")
            return
        if error is not None:
            self.notify(f"Speichern fehlgeschlagen: {error}", severity="error", timeout=10)
            return
        self.undo_stack.clear()
        self.redo_stack.clear()
        self.notify(f"Gespeichert: {self.path}")
        self.refresh_list()
        self.update_status()
        if then_exit:
            self.exit()

    async def action_quit(self) -> None:
        if isinstance(self.screen, SaveScreen):         # erst fertig speichern lassen
            return
        self.commit_editor()
        if not self.root.dirty:
            self.exit()
            return

        def done(choice: str | None) -> None:
            if choice == "save":
                self.save_now(then_exit=True)
            elif choice == "discard":
                self.exit()

        self.push_screen(ChoiceScreen("Es gibt ungespeicherte Änderungen.",
                                      [("save", "Speichern & beenden", "primary", "s"),
                                       ("discard", "Verwerfen", "error", "v"),
                                       ("cancel", "Abbrechen", "default", "a")]), done)


# --- Einrichtung für den Dateimanager ------------------------------------------------------

# Terminals in der Reihenfolge, in der sie gesucht werden, mit den Argumenten vor dem Befehl
TERMINALS = [("gnome-terminal", ["--"]), ("kgx", ["--"]), ("ptyxis", ["--"]),
             ("konsole", ["-e"]), ("xfce4-terminal", ["-x"]), ("mate-terminal", ["-x"]),
             ("kitty", []), ("alacritty", ["-e"]), ("wezterm", ["start", "--"]),
             ("foot", []), ("xterm", ["-e"])]
INTEGRATION_MARK = "# Angelegt von zipnav --install-nemo-action"
NEMO_EXTENSIONS = "zip;jar;war;ear;aar;apk;epub;whl;docx;xlsx;pptx;odt;ods;odp;"
MIME_TYPES = ("application/zip;application/java-archive;application/x-java-archive;"
              "application/epub+zip;application/vnd.android.package-archive;")


def find_terminal(override: str | None = None) -> list[str] | None:
    if override:
        return shlex.split(override)
    for name, args in TERMINALS:
        path = shutil.which(name)
        if path:
            return [path] + args
    return None


def zipnav_command() -> list[str]:
    """So wird zipnav gerade aufgerufen, als absolute Pfade."""
    script = os.path.abspath(sys.argv[0])
    if script.endswith(".py"):
        return [sys.executable, script]
    return [script]


def desktop_quote(arg: str) -> str:
    """Quoting nach der Desktop-Entry-Spezifikation (nur doppelte Anführungszeichen)."""
    if arg and not re.search(r'[\s"\'\\`$<>~|&;*?#()]', arg):
        return arg
    quoted = re.sub(r'(["`$\\])', r"\\\1", arg)
    return '"' + quoted.replace("\\", "\\\\") + '"'   # zweite Stufe: Escapes in Strings


def integration_files(data_home: str) -> dict[str, str]:
    return {"nemo": os.path.join(data_home, "nemo", "actions", "zipnav.nemo_action"),
            "desktop": os.path.join(data_home, "applications", "zipnav.desktop")}


def default_data_home() -> str:
    return os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")


def install_integration(terminal: list[str], command: list[str], data_home: str) -> list[str]:
    """Schreibt Nemo-Aktion und .desktop-Datei. Liefert Meldungen für die Ausgabe."""
    files = integration_files(data_home)
    full = terminal + command
    contents = {
        "nemo": "\n".join([
            INTEGRATION_MARK, "[Nemo Action]", "Active=true", "Name=Mit zipnav öffnen",
            "Comment=%f in zipnav öffnen",
            "Exec=" + " ".join(shlex.quote(a) for a in full) + " %F",
            "Icon-Name=package-x-generic", "Selection=s", "Extensions=" + NEMO_EXTENSIONS,
            "Quote=double", ""]),
        "desktop": "\n".join([
            INTEGRATION_MARK, "[Desktop Entry]", "Type=Application", "Name=zipnav",
            "Comment=ZIP-Archive durchsuchen und Textdateien darin bearbeiten",
            "Exec=" + " ".join(desktop_quote(a) for a in full) + " %f",
            "Icon=package-x-generic", "Terminal=false", "Categories=Utility;",
            "MimeType=" + MIME_TYPES, ""]),
    }
    messages = []
    for kind, path in files.items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                if INTEGRATION_MARK not in f.read():
                    os.replace(path, path + ".bak")
                    messages.append(f"Vorhandene fremde Datei gesichert: {path}.bak")
        with open(path, "w", encoding="utf-8") as f:
            f.write(contents[kind])
        messages.append(f"Geschrieben: {path}")
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", os.path.dirname(files["desktop"])],
                       capture_output=True)
    return messages


def uninstall_integration(data_home: str) -> list[str]:
    messages = []
    for path in integration_files(data_home).values():
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            ours = INTEGRATION_MARK in f.read()
        if ours:
            os.remove(path)
            messages.append(f"Entfernt: {path}")
        else:
            messages.append(f"Nicht von zipnav angelegt, bleibt: {path}")
    return messages or ["Nichts zu entfernen."]


def run_check(path: str) -> int:
    """zipnav --test: prüft ohne Oberfläche. 0 = in Ordnung (Warnungen erlaubt), 1 = Fehler."""
    try:
        arch = Archive.open_path(path)
        if arch.zf is None:
            raise OSError("Datei gibt es nicht")
    except (zipfile.BadZipFile, OSError) as ex:
        print(f"zipnav: {path}: {ex}", file=sys.stderr)
        return 2
    checked, problems = check_archive(arch)
    for p in problems:
        print(f"{p.severity.upper():<8} {' › '.join(p.chain)}: {p.message}")
    errors = sum(1 for p in problems if p.severity == "Fehler")
    warnings = len(problems) - errors
    print(f"{path}: {plural(checked, 'Datei', 'Dateien')} geprüft, "
          f"{plural(errors, 'Fehler', 'Fehler')}, {plural(warnings, 'Warnung', 'Warnungen')}.")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="zipnav", description="ZIP-Archive in einer TUI durchsuchen "
                                 "und Textdateien darin bearbeiten.")
    ap.add_argument("archive", nargs="?", help="ZIP-Datei (auch .jar, .war, .docx, …); existiert sie nicht, "
                    "wird sie beim Speichern angelegt. Auch als ARCHIV/PFAD möglich")
    ap.add_argument("pfad", nargs="?", help="Datei oder Ordner im Archiv, der gleich geöffnet "
                    "wird, auch in verschachtelten Archiven (z. B. lib/x.jar/META-INF/MANIFEST.MF); "
                    "mit :ZEILE springt der Editor zur Zeile")
    ap.add_argument("-d", "--diff", metavar="ANDERES", help="gleich mit dem Archiv ANDERES "
                    "vergleichen (bei PFAD in einem verschachtelten Archiv: mit diesem)")
    ap.add_argument("-b", "--backup", action="store_true",
                    help="vor dem Speichern eine Sicherung ARCHIV.bak anlegen")
    ap.add_argument("-t", "--test", action="store_true",
                    help="nur prüfen, ohne Oberfläche (Rückgabewert 0 = in Ordnung, "
                    "1 = Fehler gefunden, 2 = nicht lesbar)")
    group = ap.add_argument_group("Einrichtung für den Dateimanager (Nemo, „Öffnen mit“)")
    group.add_argument("--install-nemo-action", action="store_true",
                       help="Kontextmenü-Eintrag „Mit zipnav öffnen“ für Nemo und eine "
                       ".desktop-Datei für „Öffnen mit“ anlegen")
    group.add_argument("--uninstall-nemo-action", action="store_true",
                       help="beides wieder entfernen")
    group.add_argument("--terminal", metavar="BEFEHL",
                       help="Terminal für die Einrichtung, z. B. „kitty“ oder "
                       "„xfce4-terminal -x“ (sonst automatisch gesucht)")
    args = ap.parse_args(argv)
    if args.install_nemo_action or args.uninstall_nemo_action:
        if args.uninstall_nemo_action:
            print("\n".join(uninstall_integration(default_data_home())))
            sys.exit(0)
        terminal = find_terminal(args.terminal)
        if terminal is None:
            print("zipnav: kein Terminal gefunden – bitte mit --terminal angeben, "
                  "z. B. --terminal 'xterm -e'", file=sys.stderr)
            sys.exit(1)
        print("\n".join(install_integration(terminal, zipnav_command(), default_data_home())))
        print(f"Terminal: {' '.join(terminal)}\nNemo erkennt den Eintrag meist sofort, "
              "sonst einmal „nemo -q“ ausführen.")
        sys.exit(0)
    if not args.archive:
        ap.error("ARCHIV fehlt")
    if args.test:
        sys.exit(run_check(args.archive))
    archive, start = args.archive, args.pfad
    if start is None:
        archive, start = split_archive_arg(archive)
    if os.path.isdir(archive):
        sys.exit(f"zipnav: {archive} ist ein Verzeichnis")
    try:
        app = ZipNavApp(archive, args.backup, start, args.diff)
    except (zipfile.BadZipFile, OSError) as ex:
        sys.exit(f"zipnav: {archive}: {ex}")
    app.run()


if __name__ == "__main__":
    main()
