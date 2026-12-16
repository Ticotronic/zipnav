# zipnav

Eine Terminal-Oberfläche (TUI), mit der man ZIP-Archive wie Ordner durchsucht, Textdateien
darin direkt bearbeitet und das Archiv wieder speichert. Das geht auch in verschachtelten
Archiven, etwa einem `.jar` in einem `.zip`.

- **Navigieren wie im Dateimanager:** Ordner und verschachtelte Archive (`.jar`, `.war`,
  `.zip`, `.docx`, `.epub`, …) öffnet man mit Enter.
- **Eingebauter Editor** mit Syntax-Highlighting. Zeichenkodierung (UTF-8, UTF-16 mit BOM,
  cp1252/Latin-1) und Zeilenenden (CRLF/LF) jeder Datei bleiben erhalten.
- **Suchen und Ersetzen im Editor** (Strg+F / Strg+H), einzeln oder alles auf einmal.
- **Archiv prüfen** (`t` oder `zipnav --test archiv.zip`): Prüfsummen aller Einträge, auch in
  verschachtelten Archiven, dazu Warnungen zu doppelten Namen, unsicheren Pfaden und
  verschlüsselten Einträgen.
- **Archiv-Info** (`a`): Dateien, Ordner, Größen, Ersparnis, Kompressionsarten, Zeitraum und bei
  Java die Klassen nach Java-Version. Der Archivkommentar lässt sich dort bearbeiten.
- **Sortierung umschaltbar** nach Name, Größe, Ersparnis durch Kompression oder Datum, mit einer
  Spalte für die gepackte Größe.
- **Inhaltssuche** über das ganze Archiv, auch in verschachtelten Archiven, wahlweise mit
  Groß/klein und regulären Ausdrücken. Enter auf einem Treffer springt direkt zur Zeile.
- **Änderungsübersicht vor dem Speichern:** Strg+S zeigt zuerst, was neu, gelöscht, geändert
  oder umbenannt ist (auch in verschachtelten Archiven), mit Diff für Textdateien.
- **Austausch mit der Platte:** Dateien und Ordner importieren, Einträge durch Dateien
  ersetzen (z. B. Binaries) und exportieren. Dateien lassen sich auch per Drag & Drop aus dem
  Dateimanager ins Terminal ziehen.
- **Rückgängig und Wiederholen** für Löschen, Umbenennen, Ersetzen, Importieren und
  bearbeitete Dateien, bis zum nächsten Speichern.
- **Kompression pro Eintrag umstellen** (`m`): „gespeichert“ oder „Deflate“, für einzelne Dateien,
  markierte oder ganze Ordner, z. B. für `mimetype` in epub- oder ODF-Dateien.
- **Zwei Archive vergleichen** (`v` oder `zipnav alt.jar --diff neu.jar`): neue, entfernte und
  geänderte Dateien, auch in verschachtelten Archiven, mit Diff für Text und `.class`-Dateien.
- **Java-Klassen lesbar:** `.class`-Dateien zeigen Java-Version, Felder und Methoden mit
  Generics, wie `javap -p`, auch ohne installiertes JDK. Enter zeigt den Bytecode über
  `javap -c` (dafür wird ein JDK gebraucht).
- **Sicheres Speichern:** Es läuft im Hintergrund mit Fortschrittsanzeige und lässt sich mit
  Esc abbrechen, dann bleibt die Datei unverändert. Das Archiv wird in eine temporäre Datei geschrieben, geprüft und
  dann in einem Schritt gegen das Original getauscht. Reihenfolge, Kompressionsart, Rechte,
  Zeitstempel und Kommentare der Einträge bleiben erhalten.

## Installation

**Ubuntu / Debian / Linux Mint** (mit [pipx](https://pipx.pypa.io)):

```bash
sudo apt install pipx git && pipx ensurepath
pipx install git+https://github.com/Ticotronic/zipnav
pipx inject zipnav "textual[syntax]"        # Syntax-Highlighting
```

Aktualisieren: `pipx reinstall zipnav`. Das holt immer den neuesten Stand von GitHub.
`pipx upgrade` erkennt neue Commits nur, wenn sich die Versionsnummer geändert hat.

**NixOS / Nix:**

```bash
nix run github:Ticotronic/zipnav -- archiv.zip
```

Als Paket in einer eigenen Flake:
`inputs.zipnav.url = "github:Ticotronic/zipnav";` und dann
`zipnav.packages.${system}.default`.

**Ohne Installation:** `pip install "textual[syntax]"` und `python3 zipnav.py archiv.zip`.

## Benutzung

```bash
zipnav archiv.zip       # öffnen; existiert die Datei nicht, wird sie beim Speichern angelegt
zipnav -b archiv.zip    # vor dem Speichern archiv.zip.bak anlegen

# direkt an eine Stelle springen, auch durch verschachtelte Archive:
zipnav app.jar BOOT-INF/classes/application.yml
zipnav app.war WEB-INF/lib/core.jar/META-INF/MANIFEST.MF
zipnav app.jar BOOT-INF/classes/application.yml:42     # mit Zeile
zipnav app.jar/BOOT-INF/classes/application.yml        # Archiv und Pfad in einem

# zwei Versionen vergleichen (auch ein verschachteltes Archiv mit einer Datei):
zipnav app-1.0.jar --diff app-1.1.jar
zipnav app.war WEB-INF/lib/core.jar --diff core-neu.jar

# nur prüfen, ohne Oberfläche (Rückgabewert 0 = in Ordnung, 1 = Fehler, 2 = nicht lesbar):
zipnav --test app.war
```

| Taste | Funktion |
|---|---|
| ↑ ↓ (j k) | in der Liste bewegen; rechts erscheint die Vorschau |
| Enter, → (l) | Ordner/Archiv öffnen bzw. in den Editor springen |
| ←, Backspace (h) | eine Ebene hoch |
| Esc | aus dem Editor zurück in die Liste |
| Strg+F | im Editor: Suchleiste (Großbuchstaben im Suchbegriff = genaue Schreibweise) |
| Strg+H, Strg+R | im Editor: Suchen und Ersetzen |
| Enter, ↓, F3 / ↑, Umschalt+F3 | in der Suchleiste: nächster / vorheriger Treffer |
| Enter im Ersetzen-Feld | markierten Treffer ersetzen und zum nächsten springen |
| Strg+R in der Suchleiste | alle Treffer ersetzen (mit Strg+Z rückgängig) |
| Strg+S | Änderungen anzeigen; ein zweites Strg+S (oder s) speichert alle Ebenen |
| c | Änderungen anzeigen, ohne zu speichern |
| m | Kompression der markierten Einträge bzw. des Eintrags oder Ordners umstellen (gespeichert / Deflate) |
| v | das geöffnete Archiv (auch ein verschachteltes) mit einer Datei von der Platte vergleichen; Enter springt zur Datei |
| Strg+Q, q | beenden (fragt bei ungespeicherten Änderungen) |
| n / N | neue Datei / neuer Ordner (Pfade wie `conf/app.yml` möglich) |
| r, F2 | umbenennen oder verschieben |
| d, Entf | löschen |
| Leertaste / Strg+A / Esc | markieren / alle markieren / Markierung aufheben. Löschen, Export und Umbenennen (= Verschieben in einen Ordner) wirken dann auf alle markierten |
| u, Strg+Z / Strg+Y | in der Liste: letzte Änderung rückgängig machen / wiederholen |
| i | Datei oder Ordner von der Platte importieren |
| R | markierte Datei durch eine Datei von der Platte ersetzen |
| x | markierte Datei oder Ordner auf die Platte exportieren |
| e | im externen Editor (`$VISUAL`/`$EDITOR`) öffnen |
| Enter auf `.class` | Bytecode mit `javap -c -p` anzeigen; nochmal Enter zurück zur Übersicht |
| a | Archiv-Info: Zahlen zum geöffneten Archiv; dort bearbeitet k den Archivkommentar (Strg+S übernimmt) |
| t | das ganze Archiv prüfen (Prüfsummen, auch verschachtelt); Enter springt zum Problem |
| o / O | Sortierung wechseln (Name, Größe, Ersparnis, Datum) / umkehren; auch per Klick auf den Spaltenkopf |
| / | Liste filtern |
| s, Strg+F | im ganzen Archiv suchen (Dateinamen und Inhalte) |
| ?, F1 | alle Tasten anzeigen |

Änderungen im Editor übernimmt zipnav automatisch, sobald man zu einer anderen Datei wechselt.
Auf die Platte geschrieben wird erst mit Strg+S. Ein ● markiert, was noch nicht gespeichert ist.

### Einschränkungen

- Archive mit verschlüsselten oder doppelten Einträgen oder mit einer nicht unterstützten
  Kompression (z. B. Deflate64) öffnet zipnav nur zum Lesen.
- Beim Speichern werden alle Einträge neu komprimiert. Der Inhalt bleibt gleich, die
  Dateigröße kann sich minimal ändern.
- Geöffnete verschachtelte Archive liegen vollständig im Arbeitsspeicher.
- Beim Export werden Einträge mit unsicheren Pfaden (`../`, absolute Pfade) übersprungen.

## Integration in Nemo (Cinnamon) und „Öffnen mit“

```bash
zipnav --install-nemo-action
```

Das legt zwei Dateien an: `~/.local/share/nemo/actions/zipnav.nemo_action` für den Eintrag
„Mit zipnav öffnen“ im Rechtsklick-Menü und `~/.local/share/applications/zipnav.desktop`, damit
zipnav unter „Öffnen mit“ erscheint und sich als Standard für ZIP- und JAR-Dateien wählen lässt.
Den Pfad zu zipnav und das Terminal erkennt der Befehl selbst. Ein anderes Terminal gibst du mit
`--terminal` vor, z. B. `--terminal kitty` oder `--terminal "xfce4-terminal -x"`. Eine
vorhandene fremde Datei gleichen Namens wird als `.bak` gesichert.

Nemo erkennt den Eintrag meist sofort, sonst einmal `nemo -q` ausführen. Entfernen geht mit
`zipnav --uninstall-nemo-action`. Nach einem Umzug von zipnav (z. B. von einer Installation
im venv zu pipx) den Befehl einfach noch einmal ausführen.

## Entwicklung

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[syntax,dev]"
.venv/bin/pytest          # oder unter Nix: nix develop -c pytest
```

Die Oberflächentests laufen mit Textuals Pilot, also ohne echtes Terminal.

## Lizenz

[MIT](LICENSE)
