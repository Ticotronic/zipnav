"""Oberflächentests mit Textuals Pilot (laufen ohne echtes Terminal)."""
import asyncio
import io
import zipfile

from textual import events

from zipnav import Coordinate, ZipNavApp


def keys(app):
    t = app.table
    return [t.coordinate_to_cell_key(Coordinate(r, 0)).row_key.value for r in range(t.row_count)]


def select(app, key):
    app.table.move_cursor(row=keys(app).index(key))


def run(coro):
    asyncio.run(coro)


async def wait_saved(pilot, app):
    """Speichern läuft im Hintergrund: warten, bis es fertig ist."""
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_edit_text_keeps_encoding_and_line_endings(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "README.md")
            await pilot.pause()
            await pilot.press("enter", *"X", "escape")
            select(app, "docs/")
            await pilot.press("enter")
            await pilot.pause()
            select(app, "docs/latin.txt")
            await pilot.pause()
            assert app.cur.encoding == "cp1252"
            app.editor.insert(" €", (0, 5))
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert type(app.screen).__name__ == "ReviewScreen"
            assert len(app.screen.changes) == 2
            await pilot.press("ctrl+s")
            await wait_saved(pilot, app)
            assert not app.root.dirty
    run(scenario())
    with zipfile.ZipFile(sample_zip) as z:
        assert z.read("README.md") == b"X# Titel\r\nZeile zwei\r\n"
        assert z.read("docs/latin.txt") == "Grüße € aus Köln\n".encode("cp1252")


def test_nested_jar_edit_and_new_file(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "lib/")
            await pilot.press("enter")
            await pilot.pause()
            select(app, "lib/inner.jar")
            await pilot.press("enter")
            await pilot.pause()
            assert [lvl.entry for lvl in app.levels] == [None, "lib/inner.jar"]
            select(app, "app.properties")
            await pilot.pause()
            app.editor.load_text("greeting=servus\n")
            await pilot.press("n", *"conf/neu.txt", "enter")
            await pilot.pause()
            await pilot.press("ctrl+q")
            await pilot.pause()
            await pilot.press("s")                    # Speichern & beenden
            await wait_saved(pilot, app)
    run(scenario())
    with zipfile.ZipFile(sample_zip) as z:
        inner = zipfile.ZipFile(io.BytesIO(z.read("lib/inner.jar")))
        assert inner.read("app.properties") == b"greeting=servus\n"
        assert "conf/neu.txt" in inner.namelist()
        assert z.namelist()[0] == "mimetype"


def test_drop_import_and_replace(sample_zip, tmp_path):
    disk = tmp_path / "disk"
    disk.mkdir()
    (disk / "a b.txt").write_text("gezogen\n")
    (disk / "ersatz.bin").write_bytes(b"\x00NEU")

    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            app.table.focus()
            app.table.post_message(events.Paste(f"'{disk / 'a b.txt'}' "))
            await pilot.pause()
            await pilot.press("j")
            await pilot.pause()
            assert "a b.txt" in keys(app)
            select(app, "bin/")
            await pilot.press("enter")
            await pilot.pause()
            select(app, "bin/blob.bin")
            await pilot.press("R")
            await pilot.pause()
            app.screen.query_one("#path").value = str(disk / "ersatz.bin")
            await pilot.press("enter", "ctrl+s", "s")
            await wait_saved(pilot, app)
    run(scenario())
    with zipfile.ZipFile(sample_zip) as z:
        assert z.read("a b.txt") == b"gezogen\n"
        assert z.read("bin/blob.bin") == b"\x00NEU"


def test_delete_needs_confirmation(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "src/")
            await pilot.press("d", "n")
            await pilot.pause()
            assert "src/" in keys(app)
            await pilot.press("d", "j")
            await pilot.pause()
            assert "src/" not in keys(app)
    run(scenario())


def test_search_jumps_into_nested_archive(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.press("s")
            await pilot.pause()
            await pilot.press(*"hallo", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert len(app.screen.hits) == 1
            await pilot.press("down", "enter")
            await pilot.pause()
            assert [lvl.entry for lvl in app.levels] == [None, "lib/inner.jar"]
            assert app.focused is app.editor
            assert app.editor.selected_text == "hallo"
            await pilot.press("escape", "s")          # Suchbegriff bleibt erhalten
            await pilot.pause()
            assert app.screen.query_one("#query").value == "hallo"
    run(scenario())


def test_review_lists_changes_and_escape_does_not_save(sample_zip):
    before = sample_zip.read_bytes()

    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "README.md")
            await pilot.pause()
            await pilot.press("enter", *"X", "escape", "c")
            await pilot.pause()
            screen = app.screen
            assert [c.kind for c in screen.changes] == ["geändert"]
            diff = str(screen.query_one("#diff").render())
            assert "-# Titel" in diff and "+X# Titel" in diff
            await pilot.press("escape")
            await pilot.pause()
            assert app.root.dirty
    run(scenario())
    assert sample_zip.read_bytes() == before


def test_find_and_replace_in_editor(tmp_path):
    path = tmp_path / "f.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("a.txt", "Foo foo\r\nbar FOO\r\nfoo\r\n")

    async def scenario():
        app = ZipNavApp(str(path))
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            await pilot.press("enter", "ctrl+f", *"foo")
            await pilot.pause()
            ed = app.editor
            assert (ed.selection.start, ed.selected_text) == ((0, 0), "Foo")   # ohne Groß/klein
            assert str(app.query_one("#findcount").render()) == "1/4"
            await pilot.press("enter", "enter", "enter", "enter")             # Umlauf zum Anfang
            assert ed.selection.start == (0, 0)
            await pilot.press("up")
            assert ed.selection.start == (2, 0)
            app.query_one("#find").value = "FOO"                              # Großbuchstaben = genau
            await pilot.pause()
            assert str(app.query_one("#findcount").render()) == "1/1"
            await pilot.press("escape")
            assert app.focused is ed
            ed.move_cursor((0, 0))
            await pilot.press("ctrl+h")
            app.query_one("#find").value = "foo"
            await pilot.pause()
            await pilot.press("tab", *"baz", "enter")                         # einzeln ersetzen
            await pilot.pause()
            assert ed.document.lines[0] == "baz foo"
            assert ed.selection.start == (0, 4)                               # nächster markiert
            await pilot.press("ctrl+r")                                       # alle ersetzen
            await pilot.pause()
            assert ed.text == "baz baz\r\nbar baz\r\nbaz\r\n"
            await pilot.press("escape", "ctrl+z")
            assert ed.text == "baz foo\r\nbar FOO\r\nfoo\r\n"
            await pilot.press("ctrl+y")
            await pilot.press("ctrl+s", "s")
            await wait_saved(pilot, app)
    run(scenario())
    with zipfile.ZipFile(path) as z:
        assert z.read("a.txt") == b"baz baz\r\nbar baz\r\nbaz\r\n"


def test_start_path_opens_nested_file_at_line(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip), start="lib/inner.jar/META-INF/MANIFEST.MF:1")
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            assert [lvl.entry for lvl in app.levels] == [None, "lib/inner.jar"]
            assert app.prefix == "META-INF/"
            assert app.cur.name == "META-INF/MANIFEST.MF"
            assert app.focused is app.editor and app.editor.cursor_location == (0, 0)
            await pilot.press("escape", "left", "left")      # zurück: Wurzel des jars, dann lib/
            await pilot.pause()
            assert len(app.levels) == 1 and app.prefix == "lib/"
    run(scenario())


def test_start_path_not_found_opens_root(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip), start="gibtsnicht")
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            assert app.prefix == "" and len(app.levels) == 1
            assert any("gibtsnicht" in n.message for n in app._notifications)
    run(scenario())


def test_undo_redo_structure_and_edits(sample_zip):
    before = {n: zipfile.ZipFile(sample_zip).read(n) for n in zipfile.ZipFile(sample_zip).namelist()}

    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "src/")
            await pilot.press("d", "j")                         # 1. Ordner löschen
            await pilot.pause()
            select(app, "README.md")
            await pilot.press("r")
            await pilot.pause()
            app.screen.query_one("Input").value = "LIESMICH.md"
            await pilot.press("enter")                          # 2. umbenennen
            await pilot.pause()
            await pilot.press("enter", *"neu ", "escape")       # 3. bearbeiten
            await pilot.press("left")                           # (Bearbeitung übernehmen)
            await pilot.pause()
            select(app, "lib/")
            await pilot.press("enter")
            await pilot.pause()
            select(app, "lib/inner.jar")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("n", *"x.txt", "enter")           # 4. neue Datei im jar
            await pilot.press("escape")
            await pilot.pause()
            assert app.root.dirty and len(app.undo_stack) == 4

            await pilot.press("u")                              # 4 zurück: Datei im jar weg
            await pilot.pause()
            assert [lvl.entry for lvl in app.levels] == [None, "lib/inner.jar"]
            assert "x.txt" not in app.arch.entries
            await pilot.press("u")                              # 3 zurück: Text wieder alt
            await pilot.pause()
            assert app.root.read("LIESMICH.md") == before["README.md"]
            await pilot.press("ctrl+y")                         # 3 wiederholen
            await pilot.pause()
            assert app.root.read("LIESMICH.md").startswith(b"neu ")
            await pilot.press("u", "u", "u")                    # 3, 2, 1 zurück
            await pilot.pause()
            assert set(app.root.entries) == set(before)
            assert not app.root.dirty                           # wieder wie geöffnet
            await pilot.press("u")
            await pilot.pause()
            assert app._notifications and "Nichts" in list(app._notifications)[-1].message
    run(scenario())


def test_save_clears_undo(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "README.md")
            await pilot.press("d", "j", "ctrl+s", "s")
            await wait_saved(pilot, app)
            assert not app.undo_stack and not app.root.dirty
    run(scenario())


def test_multi_select_delete_move_export(sample_zip, tmp_path):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "bin/")
            await pilot.press("space")                          # bin/ markiert, Cursor weiter
            select(app, "README.md")
            await pilot.press("space")
            await pilot.pause()
            assert app.marks == {"bin/", "README.md"}
            assert "2 markiert" in str(app.query_one("#crumbs").render())
            await pilot.press("d", "j")
            await pilot.pause()
            assert not app.root.path_exists("bin") and "README.md" not in app.root.entries
            assert not app.marks
            await pilot.press("u")                              # ein Schritt holt beide zurück
            await pilot.pause()
            assert app.root.path_exists("bin") and "README.md" in app.root.entries

            select(app, "docs/")
            await pilot.press("space")
            select(app, "src/")
            await pilot.press("space", "r")
            await pilot.pause()
            app.screen.query_one("Input").value = "alt/zeug"
            await pilot.press("enter")
            await pilot.pause()
            assert "alt/zeug/docs/latin.txt" in app.root.entries
            assert "alt/zeug/src/Main.java" in app.root.entries
            assert app.current_key() is not None

            select(app, "alt/")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")                          # in alt/zeug/
            await pilot.pause()
            await pilot.press("ctrl+a")
            assert app.marks == {"alt/zeug/docs/", "alt/zeug/src/"}
            await pilot.press("x")
            await pilot.pause()
            app.screen.query_one("#path").value = str(tmp_path / "out")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("escape")                         # Markierung aufheben
            assert not app.marks
    run(scenario())
    assert (tmp_path / "out" / "docs" / "latin.txt").exists()
    assert (tmp_path / "out" / "src" / "Main.java").exists()


def test_class_file_summary_and_javap(tmp_path):
    import shutil
    from java_classes import CLASSES
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        for name, data in CLASSES.items():
            z.writestr(name, data)
    path = tmp_path / "app.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("lib/demo.jar", inner.getvalue())

    async def scenario():
        app = ZipNavApp(str(path), start="lib/demo.jar/com/example/Demo.class")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            info = str(app.query_one("#infotext").render())
            assert "Java 17" in info and "public static void main(String...)" in info
            if not shutil.which("javap"):
                return
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Code:" in str(app.query_one("#infotext").render())
            assert app.focused is app.query_one("#info")
            await pilot.press("escape", "enter")                  # zurück zur Zusammenfassung
            await pilot.pause()
            assert "Java 17" in str(app.query_one("#infotext").render())
    run(scenario())


def test_save_shows_progress_and_can_be_cancelled(sample_zip):
    import threading
    import zipnav
    before = sample_zip.read_bytes()
    seen = []

    async def scenario():
        app = ZipNavApp(str(sample_zip))
        started = threading.Event()

        def slow_save(path, backup, progress, cancelled):
            progress("Schreibe", 3, 10, "README.md")
            started.set()
            while not cancelled():
                threading.Event().wait(0.01)
            raise zipnav.SaveCancelled("Speichern abgebrochen")

        async with app.run_test(size=(120, 35)) as pilot:
            select(app, "README.md")
            await pilot.press("d", "j")
            await pilot.pause()
            app.root.save = slow_save
            await pilot.press("ctrl+s", "s")
            while not started.is_set():
                await pilot.pause(0.02)
            await pilot.pause(0.1)
            screen = app.screen
            seen.append(type(screen).__name__)
            seen.append(str(screen.query_one("#savedetail").render()))
            await pilot.press("ctrl+q")                       # während des Speicherns: nichts
            await pilot.press("escape")
            await wait_saved(pilot, app)
            assert type(app.screen).__name__ == "Screen"
            assert app.root.dirty                             # nichts gespeichert
            assert "abgebrochen" in list(app._notifications)[-1].message
    run(scenario())
    assert seen == ["SaveScreen", "Schreibe 4/10: README.md"]
    assert sample_zip.read_bytes() == before


def test_compare_screen_and_jump(two_versions):
    v1, v2 = two_versions

    async def scenario():
        app = ZipNavApp(str(v1), compare_with=str(v2))
        async with app.run_test(size=(140, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            screen = app.screen
            assert type(screen).__name__ == "CompareScreen"
            assert len(screen.items) == 6
            assert "1 entfernt" in str(screen.query_one("#cmpstatus").render())
            core = next(i for i, d in enumerate(screen.items) if d.chain[0] == "lib/core.jar")
            screen.query_one("#diffs").highlighted = core
            await pilot.pause()
            assert "interface com.example.Demo$Shape" in str(screen.query_one("#cmpdiff").render())
            await pilot.press("enter")                     # zur Klasse im jar springen
            await pilot.pause()
            assert [lvl.entry for lvl in app.levels] == [None, "lib/core.jar"]
            assert app.current_key() == "com/example/Demo.class"

            await pilot.press("v")                         # im jar: mit einer Datei vergleichen
            await pilot.pause()
            app.screen.query_one("#path").value = str(v2)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "A: app-1.0.zip › lib/core.jar" in str(app.screen.query("Label")[1].render())
    run(scenario())


def test_compression_dialog_review_and_undo(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            select(app, "mimetype")
            await pilot.pause()
            await pilot.press("m")
            await pilot.pause()
            assert "jetzt: gespeichert" in str(app.screen.query("Label").first().render())
            await pilot.press("d")
            await pilot.pause()
            assert app.root.entries["mimetype"].info.compress_type == zipfile.ZIP_DEFLATED
            assert app.current_key() == "mimetype"
            assert str(app.query_one("#fileinfo").render()).endswith("LF · Deflate")
            await pilot.press("c")
            await pilot.pause()
            assert "Kompression: gespeichert → Deflate" in \
                str(app.screen.query_one("#changes").get_option_at_index(0).prompt)
            await pilot.press("escape", "u")
            await pilot.pause()
            assert app.root.entries["mimetype"].info.compress_type == zipfile.ZIP_STORED
            assert not app.root.dirty
            select(app, "docs/")                               # ganzer Ordner
            await pilot.press("m", "g")
            await pilot.pause()
            await pilot.press("ctrl+s", "s")
            await wait_saved(pilot, app)
    run(scenario())
    with zipfile.ZipFile(sample_zip) as z:
        assert z.getinfo("docs/latin.txt").compress_type == zipfile.ZIP_STORED
        assert z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED


def test_sort_keys_and_header_click(sample_zip):
    from textual.widgets import DataTable

    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(140, 35)) as pilot:
            await pilot.pause()
            files = lambda: [k for k in keys(app) if not k.endswith("/")]     # noqa: E731
            labels = lambda: [str(c.label) for c in app.table.columns.values()]  # noqa: E731
            assert files() == ["mimetype", "README.md"] and "Name ▲" in labels()
            await pilot.press("o")                             # Größe, absteigend
            await pilot.pause()
            assert app.sort_mode == "size" and files() == ["README.md", "mimetype"]
            assert "Größe ▼" in labels()
            await pilot.press("O")                             # umkehren
            await pilot.pause()
            assert files() == ["mimetype", "README.md"]
            assert keys(app)[:2] == ["bin/", "docs/"]          # Ordner bleiben nach Namen
            t = app.table
            t.post_message(DataTable.HeaderSelected(t, t.columns[list(t.columns)[5]].key, 5,
                                                    t.columns[list(t.columns)[5]].label))
            await pilot.pause()
            assert app.sort_mode == "date" and "Geändert ▼" in labels()
            assert "Gepackt" in labels()
    run(scenario())


def test_archive_info_and_comment_edit(sample_zip):
    async def scenario():
        app = ZipNavApp(str(sample_zip))
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("a")
            await app.workers.wait_for_complete()
            await pilot.pause()
            info = str(app.screen.query_one("#infobody").render())
            assert "Dateien               6" in info and "Archivkommentar" in info
            assert "Kompression           Deflate 5×, gespeichert 1×" in info
            await pilot.press("k")
            await pilot.pause()
            assert type(app.screen).__name__ == "CommentScreen"
            app.screen.query_one("TextArea").load_text("Neuer Kommentar")
            await pilot.press("ctrl+s")                        # übernimmt, speichert nicht
            await pilot.pause()
            assert type(app.screen).__name__ == "InfoScreen"
            assert "Neuer Kommentar" in str(app.screen.query_one("#infobody").render())
            assert "(geändert)" in str(app.screen.query_one("#infobody").render())
            await pilot.press("escape", "c")
            await pilot.pause()
            assert [c.kind for c in app.screen.changes] == ["kommentar"]
            await pilot.press("escape", "u")                   # rückgängig
            await pilot.pause()
            assert app.root.comment == b"Archivkommentar" and not app.root.dirty
            await pilot.press("ctrl+y", "ctrl+s", "s")
            await wait_saved(pilot, app)
    run(scenario())
    with zipfile.ZipFile(sample_zip) as z:
        assert z.comment == b"Neuer Kommentar"


def test_check_screen_lists_problems_and_jumps(damaged_zip):
    async def scenario():
        app = ZipNavApp(str(damaged_zip))
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("t")
            await app.workers.wait_for_complete()
            await pilot.pause()
            screen = app.screen
            assert type(screen).__name__ == "CheckScreen" and not screen.running
            status = str(screen.query_one("#checkstatus").render())
            assert "2 Fehler" in status and "2 Warnungen" in status
            idx = next(i for i, p in enumerate(screen.problems) if len(p.chain) == 2)
            screen.query_one("#problems").highlighted = idx
            await pilot.press("enter")
            await pilot.pause()
            assert [lvl.entry for lvl in app.levels] == [None, "lib/inner.jar"]
            assert app.current_key() == "kaputt.txt"
    run(scenario())
