"""Tests für das Archiv-Modell und die Hilfsfunktionen (ohne Oberfläche)."""
import io
import sys
import os
import shutil
import subprocess
import zipfile

import pytest

import zipnav
from zipnav import Archive, ArchiveError


def entries(path):
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None
        return {i.filename: i for i in z.infolist()}, z.namelist(), z.comment


def test_unchanged_roundtrip_keeps_metadata(sample_zip, tmp_path):
    before, order_before, _ = entries(sample_zip)
    arch = Archive.open_path(str(sample_zip))
    arch.structure_dirty = True                       # Neuschreiben erzwingen
    out = tmp_path / "out.zip"
    arch.save(str(out))
    after, order_after, comment = entries(out)
    assert order_after == order_before
    assert comment == b"Archivkommentar"
    for name, b in before.items():
        a = after[name]
        assert (a.compress_type, a.date_time, a.external_attr, a.comment, a.CRC) == \
               (b.compress_type, b.date_time, b.external_attr, b.comment, b.CRC), name


def test_set_data_touches_only_that_entry(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    arch.set_data("README.md", b"neu")
    arch.save(str(sample_zip))
    after, _, _ = entries(sample_zip)
    with zipfile.ZipFile(sample_zip) as z:
        assert z.read("README.md") == b"neu"
    assert after["src/Main.java"].date_time == (2021, 5, 5, 12, 0, 0)
    assert after["README.md"].date_time != (1980, 1, 1, 0, 0, 0)


def test_nested_archive_changes_reach_parent_and_survive_second_save(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    e = arch.entries["lib/inner.jar"]
    e.child = Archive.from_bytes(arch.read("lib/inner.jar"), "inner.jar")
    e.child.set_data("app.properties", b"greeting=servus\n")
    e.child.add_file("conf/neu.txt", b"Hallo")
    assert arch.dirty
    arch.save(str(sample_zip))
    assert not arch.dirty
    arch.set_data("README.md", b"zweites Speichern")
    arch.save(str(sample_zip))
    with zipfile.ZipFile(sample_zip) as z:
        inner = zipfile.ZipFile(io.BytesIO(z.read("lib/inner.jar")))
        assert inner.read("app.properties") == b"greeting=servus\n"
        assert inner.read("conf/neu.txt") == b"Hallo"
        assert z.read("README.md") == b"zweites Speichern"


def test_rename_dir_keeps_order_and_rejects_conflicts(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    order = list(arch.entries)
    assert arch.rename("src/", "source") == "source/"
    assert list(arch.entries) == [n.replace("src/", "source/") for n in order]
    with pytest.raises(ArchiveError):
        arch.rename("docs/", "source")
    with pytest.raises(ArchiveError):
        arch.rename("source/", "source/sub")


def test_delete_last_file_keeps_folder(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    arch.delete("bin/blob.bin")
    assert "bin/" in arch.entries
    arch.delete("docs/")
    assert not arch.path_exists("docs")


def test_new_archive_is_created_on_save(tmp_path):
    path = tmp_path / "neu.zip"
    arch = Archive.open_path(str(path))
    arch.add_file("a/b.txt", b"inhalt")
    arch.save(str(path), backup=True)
    with zipfile.ZipFile(path) as z:
        assert z.read("a/b.txt") == b"inhalt"
    assert not os.path.exists(str(path) + ".bak")


def test_backup_and_file_mode(sample_zip):
    os.chmod(sample_zip, 0o640)
    original = sample_zip.read_bytes()
    arch = Archive.open_path(str(sample_zip))
    arch.set_data("README.md", b"x")
    arch.save(str(sample_zip), backup=True)
    assert (sample_zip.parent / "sample.zip.bak").read_bytes() == original
    assert os.stat(sample_zip).st_mode & 0o777 == 0o640


@pytest.mark.skipif(not shutil.which("zip"), reason="zip-Programm fehlt")
def test_encrypted_archive_is_read_only(tmp_path):
    (tmp_path / "geheim.txt").write_text("x")
    subprocess.run(["zip", "-q", "-P", "pw", "enc.zip", "geheim.txt"], cwd=tmp_path, check=True)
    arch = Archive.open_path(str(tmp_path / "enc.zip"))
    assert arch.read_only
    with pytest.raises(ArchiveError):
        arch.add_file("neu.txt")


@pytest.mark.parametrize("data,enc", [
    ("Grüße\r\n".encode("utf-8"), "utf-8"),
    ("Grüße\n".encode("cp1252"), "cp1252"),
    (b"\xef\xbb\xbfmit BOM\n", "utf-8"),
    ("UTF-16 ✓\n".encode("utf-16"), None),
])
def test_decode_text_roundtrip(data, enc):
    text, encoding, bom = zipnav.decode_text(data)
    if enc:
        assert encoding == enc
    assert bom + text.encode(encoding) == data


def test_decode_text_rejects_binary():
    assert zipnav.decode_text(bytes(range(256))) is None


def test_import_keeps_mode_and_reports_folder_conflict(tmp_path):
    src = tmp_path / "tools"
    (src / "leer").mkdir(parents=True)
    (src / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(src / "run.sh", 0o755)
    arch = Archive(None, "x")
    files, dirs = zipnav.build_import_plan(arch, "", [str(src)])
    zipnav.apply_import(arch, files, dirs)
    assert arch.entries["tools/run.sh"].info.external_attr >> 16 == 0o100755
    assert "tools/leer/" in arch.entries
    other = tmp_path / "x" / "tools"
    other.parent.mkdir()
    other.write_text("Datei statt Ordner")
    with pytest.raises(ArchiveError):
        zipnav.build_import_plan(arch, "", [str(other)])


def test_export_skips_path_traversal(tmp_path):
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("pkg/ok.txt", "ok")
        z.writestr("pkg/../../ausbruch.txt", "böse")
    arch = Archive.open_path(str(evil))
    dest = tmp_path / "out"
    pairs, skipped = zipnav.export_targets(arch, "pkg/", str(dest))
    assert skipped == 1
    zipnav.write_export(arch, pairs, "pkg/", str(dest))
    assert (dest / "pkg" / "ok.txt").read_text() == "ok"
    assert not (tmp_path / "ausbruch.txt").exists()


def test_parse_dropped(tmp_path):
    a = tmp_path / "a b.txt"
    a.write_text("x")
    b = tmp_path / "c"
    b.mkdir()
    assert zipnav.parse_dropped(f"'{a}' '{b}' ") == [str(a), str(b)]
    assert zipnav.parse_dropped(f"file://{str(a).replace(' ', '%20')}") == [str(a)]
    assert zipnav.parse_dropped("irgendein Text") is None


def test_search_finds_text_names_and_nested(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    hits = list(zipnav.search_archive(arch, zipnav.make_matcher("greeting")))
    assert [(h.chain, h.line, h.col) for h in hits] == [(("lib/inner.jar", "app.properties"), 0, 0)]
    hits = list(zipnav.search_archive(arch, zipnav.make_matcher("köln")))
    assert hits[0].chain == ("docs/latin.txt",)              # cp1252, ohne Groß/klein
    assert not list(zipnav.search_archive(arch, zipnav.make_matcher("köln", case=True)))
    names = [h.chain for h in zipnav.search_archive(arch, zipnav.make_matcher("MANIFEST"))]
    assert ("lib/inner.jar", "META-INF/MANIFEST.MF") in names
    hits = list(zipnav.search_archive(arch, zipnav.make_matcher(r"Zeile \w+", regex=True)))
    assert (hits[0].line, hits[0].length) == (1, 10)
    with pytest.raises(ArchiveError):
        zipnav.make_matcher("(", regex=True)


def test_collect_changes(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    assert zipnav.collect_changes(arch) == []
    arch.set_data("README.md", b"neu")
    arch.add_file("neu.txt", b"x")
    arch.delete("bin/blob.bin")
    arch.rename("src/Main.java", "src/App.java")
    e = arch.entries["lib/inner.jar"]
    e.child = Archive.from_bytes(arch.read("lib/inner.jar"), "inner.jar")
    e.child.set_data("app.properties", b"greeting=servus\n")
    kinds = {c.chain: (c.kind, c.old_name) for c in zipnav.collect_changes(arch)}
    assert kinds == {
        ("README.md",): ("geändert", None),
        ("neu.txt",): ("neu", None),
        ("bin/blob.bin",): ("gelöscht", None),
        ("src/App.java",): ("umbenannt", "src/Main.java"),
        ("lib/inner.jar", "app.properties"): ("geändert", None),
    }
    nested = next(c for c in zipnav.collect_changes(arch) if c.chain[0] == "lib/inner.jar")
    assert "+greeting=servus" in str(zipnav.change_details(nested))
    arch.save(str(sample_zip))
    assert zipnav.collect_changes(arch) == []
    arch.set_data("README.md", b"neu")                 # gleicher Inhalt wie gespeichert
    assert zipnav.collect_changes(arch) == []
    arch.set_data("README.md", b"anders")
    assert [c.kind for c in zipnav.collect_changes(arch)] == ["geändert"]


@pytest.mark.parametrize("path,expected", [
    ("", (("",), None)),
    ("docs", (("docs/",), None)),
    ("/docs/", (("docs/",), None)),
    ("README.md", (("README.md",), None)),
    ("README.md:2", (("README.md",), 1)),
    ("lib/inner.jar", (("lib/inner.jar", ""), None)),
    ("lib/inner.jar/META-INF", (("lib/inner.jar", "META-INF/"), None)),
    ("lib/inner.jar/app.properties:1", (("lib/inner.jar", "app.properties"), 0)),
    ("gibtsnicht.txt", None),
    ("README.md/innen", None),
    ("docs:3", None),
])
def test_resolve_start(sample_zip, path, expected):
    arch = Archive.open_path(str(sample_zip))
    assert zipnav.resolve_start(arch, path) == expected


def test_split_archive_arg(sample_zip, tmp_path):
    assert zipnav.split_archive_arg(str(sample_zip)) == (str(sample_zip), None)
    assert zipnav.split_archive_arg(f"{sample_zip}/lib/inner.jar/app.properties:3") == \
        (str(sample_zip), "lib/inner.jar/app.properties:3")
    neu = str(tmp_path / "neu.zip")
    assert zipnav.split_archive_arg(neu) == (neu, None)


def test_render_class_like_javap():
    from java_classes import CLASSES
    demo = zipnav.render_class(zipnav.parse_class(CLASSES["com/example/Demo.class"])).plain
    for line in [
        "public class com.example.Demo implements java.io.Serializable, Comparable<com.example.Demo>",
        "Java 17 · Klassenformat 61.0 · Quelle: Demo.java",
        "  protected long[][] grid",
        "  protected java.util.Map<String, java.util.List<Integer>> index",
        "  public Demo()",
        "  private Demo(int)",
        "  public static void main(String...)",
        "  public synchronized java.util.List<String> names(boolean, char)",
        "  public <T extends Comparable<T>> T max(java.util.List<? extends T>) "
        "throws java.io.IOException",
        "  static {}",
        "(1 vom Compiler erzeugte Methode ausgeblendet)",
    ]:
        assert line in demo, line
    assert "compareTo(Object)" not in demo                     # Bridge-Methode ausgeblendet
    shape = zipnav.render_class(zipnav.parse_class(CLASSES["com/example/Demo$Shape.class"])).plain
    assert shape.startswith("interface com.example.Demo$Shape extends Comparable<com.example.Demo$Shape>")
    color = zipnav.render_class(zipnav.parse_class(CLASSES["com/example/Demo$Color.class"])).plain
    assert color.startswith("enum com.example.Demo$Color")
    assert "$VALUES" not in color                              # synthetisches Feld ausgeblendet


def test_class_detection_and_errors():
    from java_classes import CLASSES
    data = CLASSES["com/example/Demo.class"]
    assert zipnav.looks_like_class("x.class", data[:8])
    assert zipnav.looks_like_class("ohne_endung", data[:8])
    assert not zipnav.looks_like_class("x.class", b"PK\x03\x04....")
    assert not zipnav.looks_like_class("fat-binary", b"\xca\xfe\xba\xbe\x00\x00\x00\x02")
    with pytest.raises(Exception):
        zipnav.parse_class(data[:50])
    assert zipnav.java_version(52, 0) == "Java 8"
    assert zipnav.java_version(48, 0) == "Java 1.4"
    assert zipnav.java_version(65, 0xFFFF) == "Java 21 (mit Preview-Features)"


def test_save_progress_and_cancel(sample_zip):
    before = sample_zip.read_bytes()
    arch = Archive.open_path(str(sample_zip))
    arch.set_data("README.md", b"neu")
    with pytest.raises(zipnav.SaveCancelled):
        arch.save(str(sample_zip), cancelled=lambda: True)
    assert sample_zip.read_bytes() == before
    assert [p.name for p in sample_zip.parent.iterdir()] == ["sample.zip"]   # keine Reste
    assert arch.dirty
    steps = []
    arch.save(str(sample_zip), progress=lambda *a: steps.append(a))
    n = len(arch.entries)
    assert steps[0] == ("Schreibe", 0, n, "mimetype")
    assert ("Prüfe", n, n, "") == steps[-1]
    assert not arch.dirty


def test_compare_archives(two_versions):
    v1, v2 = two_versions
    a, b = Archive.open_path(str(v1)), Archive.open_path(str(v2))
    items = {d.chain: (d.kind, d.meta_only) for d in zipnav.compare_archives(a, b)}
    assert items == {
        ("alt.txt",): ("entfernt", False),
        ("bild.bin",): ("geändert", False),
        ("config/app.yml",): ("geändert", False),
        ("lib/core.jar", "com/example/Demo.class"): ("geändert", False),
        ("lib/util.jar",): ("geändert", True),            # nur Zeitstempel im jar
        ("neu.txt",): ("neu", False),
    }
    by_chain = {d.chain: d for d in zipnav.compare_archives(a, b)}
    text = str(zipnav.diff_item_details(by_chain[("config/app.yml",)]))
    assert "-port: 8080" in text and "+port: 9090" in text
    cls = str(zipnav.diff_item_details(by_chain[("lib/core.jar", "com/example/Demo.class")]))
    assert "-public class com.example.Demo" in cls and "+interface com.example.Demo$Shape" in cls
    assert "gleich groß" in str(zipnav.diff_item_details(by_chain[("bild.bin",)]))
    # ungespeicherte Änderungen in A zählen mit, auch in geöffneten verschachtelten Archiven
    a.set_data("README.md", b"anders\n")
    e = a.entries["lib/util.jar"]
    e.child = Archive.from_bytes(a.read("lib/util.jar"), "util.jar")
    e.child.add_file("extra.txt", b"x")
    items = {d.chain: d.kind for d in zipnav.compare_archives(a, b)}
    assert items[("README.md",)] == "geändert"
    assert items[("lib/util.jar", "extra.txt")] == "entfernt"
    assert zipnav.compare_archives(b, b) == []


def test_set_compression(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    assert arch.set_compression(["mimetype"], zipfile.ZIP_STORED) == 0      # ist schon so
    assert not arch.dirty
    assert arch.set_compression(["mimetype", "docs/"], zipfile.ZIP_DEFLATED) == 1
    assert arch.set_compression(["docs/"], zipfile.ZIP_STORED) == 1
    notes = {c.chain: (c.kind, c.note) for c in zipnav.collect_changes(arch)}
    assert notes == {("mimetype",): ("geändert", "Kompression: gespeichert → Deflate"),
                     ("docs/latin.txt",): ("geändert", "Kompression: Deflate → gespeichert")}
    detail = str(zipnav.change_details(next(c for c in zipnav.collect_changes(arch))))
    assert detail.startswith("Kompression:")
    with pytest.raises(ArchiveError):
        arch.set_compression(["README.md"], zipfile.ZIP_LZMA)
    arch.save(str(sample_zip))
    with zipfile.ZipFile(sample_zip) as z:
        assert z.getinfo("mimetype").compress_type == zipfile.ZIP_DEFLATED
        assert z.getinfo("docs/latin.txt").compress_type == zipfile.ZIP_STORED
        assert z.read("docs/latin.txt") == "Grüße aus Köln\n".encode("cp1252")
    assert zipnav.collect_changes(arch) == []


def test_sort_files_and_packed(tmp_path):
    path = tmp_path / "s.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(zipfile.ZipInfo("b.txt", (2021, 1, 1, 0, 0, 0)), "x" * 1000,
                   compress_type=zipfile.ZIP_DEFLATED)
        z.writestr(zipfile.ZipInfo("A.bin", (2023, 1, 1, 0, 0, 0)), bytes(range(256)) * 2,
                   compress_type=zipfile.ZIP_STORED)
        z.writestr(zipfile.ZipInfo("c.txt", (2022, 1, 1, 0, 0, 0)), "hallo",
                   compress_type=zipfile.ZIP_DEFLATED)
    arch = Archive.open_path(str(path))
    arch.add_file("neu.txt", b"0123456789" * 200)                # ohne gepackte Größe
    files = list(arch.entries.items())
    order = lambda mode, desc: [n for n, _e in zipnav.sort_files(files, mode, desc)]
    assert order("name", False) == ["A.bin", "b.txt", "c.txt", "neu.txt"]
    assert order("name", True) == ["neu.txt", "c.txt", "b.txt", "A.bin"]
    assert order("size", True) == ["neu.txt", "b.txt", "A.bin", "c.txt"]
    assert order("saving", True) == ["b.txt", "A.bin", "c.txt", "neu.txt"]   # neu.txt: unbekannt
    assert order("saving", False)[-1] == "neu.txt"                         # unbekannt immer hinten
    assert order("date", True)[:3] == ["neu.txt", "A.bin", "c.txt"]
    assert zipnav.packed_text(arch.entries["A.bin"]) == "512 B"
    assert zipnav.packed_text(arch.entries["b.txt"]) == "11 B −99 %"
    assert zipnav.packed_text(arch.entries["neu.txt"]) == "–"


def test_archive_stats_and_java_versions(sample_zip):
    from java_classes import CLASSES
    arch = Archive.open_path(str(sample_zip))
    st = zipnav.archive_stats(arch)
    assert (st["files"], st["dirs"], st["nested"], st["encrypted"]) == (6, 5, 1, 0)
    assert st["methods"] == {"Deflate": 5, "gespeichert": 1}
    assert st["oldest"] == (2020, 1, 1, 0, 0, 0)
    arch.add_file("x/Demo.class", CLASSES["com/example/Demo.class"])
    st = zipnav.archive_stats(arch)
    assert st["classes"] == ["x/Demo.class"] and st["unknown"] == 1
    assert zipnav.java_versions(arch, st["classes"]) == {61: 1}


def test_comment_tracking_and_save(sample_zip):
    arch = Archive.open_path(str(sample_zip))
    assert arch.comment_text() == "Archivkommentar"
    arch.set_comment("Build 42 – grün ✓")
    assert arch.dirty
    [change] = zipnav.collect_changes(arch)
    assert change.kind == "kommentar"
    detail = str(zipnav.change_details(change))
    assert "-Archivkommentar" in detail and "+Build 42 – grün ✓" in detail
    arch.save(str(sample_zip))
    assert not arch.dirty and zipnav.collect_changes(arch) == []
    with zipfile.ZipFile(sample_zip) as z:
        assert z.comment.decode("utf-8") == "Build 42 – grün ✓"
    with pytest.raises(ArchiveError):
        arch.set_comment("x" * 70000)


def test_check_archive_finds_problems(damaged_zip, sample_zip):
    arch = Archive.open_path(str(damaged_zip))
    steps = []
    checked, problems = zipnav.check_archive(arch, progress=lambda *a: steps.append(a))
    found = {(p.chain, p.severity) for p in problems}
    assert found == {
        (("daten.bin",), "Fehler"),
        (("lib/inner.jar", "kaputt.txt"), "Fehler"),
        (("../ausbruch.txt",), "Warnung"),
        (("doppelt.txt",), "Warnung"),
    }
    assert any("CRC" in p.message for p in problems if p.chain == ("daten.bin",))
    assert steps[-1][1] == steps[-1][2]                      # Fortschritt bis zum Ende
    assert checked == 5                                      # README, inner.jar, ok.txt, …
    checked, problems = zipnav.check_archive(Archive.open_path(str(sample_zip)))
    assert problems == [] and checked == 8


def test_unsafe_path():
    for bad in ["../x", "a/../../x", "/etc/passwd", "C:\\x", "\\\\server\\x", "a\\..\\b"]:
        assert zipnav.unsafe_path(bad), bad
    for good in ["a/b.txt", "..hidden", "a..b/c"]:
        assert not zipnav.unsafe_path(good), good


@pytest.mark.skipif(not shutil.which("zip"), reason="zip-Programm fehlt")
def test_check_encrypted_is_warning(tmp_path):
    (tmp_path / "geheim.txt").write_text("x")
    subprocess.run(["zip", "-q", "-P", "pw", "enc.zip", "geheim.txt"], cwd=tmp_path, check=True)
    _n, problems = zipnav.check_archive(Archive.open_path(str(tmp_path / "enc.zip")))
    assert [(p.severity, p.message) for p in problems] == \
        [("Warnung", "verschlüsselt, nicht geprüft")]


def test_cli_test_exit_codes(damaged_zip, sample_zip, tmp_path):
    script = os.path.join(os.path.dirname(__file__), "..", "zipnav.py")
    run = lambda p: subprocess.run([sys.executable, script, "--test", str(p)],  # noqa: E731
                                   capture_output=True, text=True)
    bad = run(damaged_zip)
    assert bad.returncode == 1
    assert "FEHLER   lib/inner.jar › kaputt.txt" in bad.stdout
    assert "2 Fehler, 2 Warnungen" in bad.stdout
    good = run(sample_zip)
    assert good.returncode == 0 and "8 Dateien geprüft, 0 Fehler, 0 Warnungen" in good.stdout
    (tmp_path / "kein.zip").write_text("kein zip")
    assert run(tmp_path / "kein.zip").returncode == 2


def run_main(args):
    with pytest.raises(SystemExit) as ex:
        zipnav.main(args)
    return ex.value.code


def test_install_and_uninstall_nemo_action(tmp_path, monkeypatch, capsys):
    data = tmp_path / "share"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gnome-terminal"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setattr(sys, "argv", ["/home/u/.local/bin/zipnav"])
    # eine fremde Datei gleichen Namens wird gesichert, nicht überschrieben
    (data / "applications").mkdir(parents=True)
    (data / "applications" / "zipnav.desktop").write_text("[Desktop Entry]\nName=alt\n")

    assert run_main(["--install-nemo-action"]) == 0
    action = (data / "nemo" / "actions" / "zipnav.nemo_action").read_text()
    assert f"Exec={fake} -- /home/u/.local/bin/zipnav %F" in action
    assert "Name=Mit zipnav öffnen" in action and "Quote=double" in action
    desktop = (data / "applications" / "zipnav.desktop").read_text()
    assert f"Exec={fake} -- /home/u/.local/bin/zipnav %f" in desktop
    assert "MimeType=application/zip;application/java-archive;" in desktop
    assert (data / "applications" / "zipnav.desktop.bak").read_text().endswith("Name=alt\n")
    assert "gesichert" in capsys.readouterr().out

    assert run_main(["--install-nemo-action"]) == 0           # zweimal: kein neues .bak
    assert "gesichert" not in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["/opt/mein ordner/zipnav.py"])
    assert run_main(["--install-nemo-action", "--terminal", "xfce4-terminal -x"]) == 0
    action = (data / "nemo" / "actions" / "zipnav.nemo_action").read_text()
    assert f"Exec=xfce4-terminal -x {sys.executable} '/opt/mein ordner/zipnav.py' %F" in action
    desktop = (data / "applications" / "zipnav.desktop").read_text()
    assert '"/opt/mein ordner/zipnav.py" %f' in desktop

    assert run_main(["--uninstall-nemo-action"]) == 0
    assert not (data / "nemo" / "actions" / "zipnav.nemo_action").exists()
    assert not (data / "applications" / "zipnav.desktop").exists()
    assert (data / "applications" / "zipnav.desktop.bak").exists()   # fremde Datei bleibt


def test_install_without_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "leer"))
    assert run_main(["--install-nemo-action"]) == 1
    assert "kein Terminal gefunden" in capsys.readouterr().err
    assert run_main([]) == 2                                  # ohne ARCHIV: Fehlermeldung
