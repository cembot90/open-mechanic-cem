# open-mechanic auf dem Mac – Anleitung (Deutsch)

Diese Version von open-mechanic liest **alle** Sensoren aus, die dein Auto unterstützt,
zeichnet sie in drei Phasen auf (Leerlauf, erhöhte Drehzahl, Fahrt) und lässt Claude
die auffälligen Werte herausfiltern und eine Diagnose auf Deutsch erstellen
(km, Euro, deutsche Werkstattpreise).

Die Software ist **nur lesend**: sie löscht keine Fehlercodes und schreibt nichts ins Auto.

---

## Schnellstart per Doppelklick

| | Einmalig einrichten | Danach jedes Mal |
|---|---|---|
| **Mac** | `Installieren-Mac.command` | `Start-Mac.command` |
| **Windows** | `Installieren-Windows.bat` | `Start-Windows.bat` |

Die Installation legt eine eigene Python-Umgebung an, installiert alles und öffnet die `.env`
zum Eintragen des API-Schlüssels. Der Start öffnet das Cockpit im Browser – das Fenster offen
lassen, solange du es nutzt.

- **Mac:** Beim ersten Mal blockiert macOS heruntergeladene Skripte evtl. („nicht verifizierter
  Entwickler“). Dann **Rechtsklick → Öffnen → Öffnen**. Voraussetzung: Python 3.11+
  (`brew install python@3.12` oder python.org).
- **Windows:** Python 3.11+ von python.org installieren und dabei **„Add python.exe to PATH“**
  anhaken. Falls SmartScreen warnt: „Weitere Informationen → Trotzdem ausführen“.

---

## 0. Die Bedienoberfläche im Browser (Mac & Windows)

```bash
open-mechanic serve --open
```

Öffnet das **Cockpit** unter http://127.0.0.1:8765 – alles per Klick, ohne Terminal-Befehle:

- **Cockpit:** Adapter verbinden (oder „Adapter suchen“), Live-Rundinstrumente (Drehzahl, Tempo,
  Kühlmittel, Spannung, Last, Ladedruck, DPF-Differenzdruck), Fehlercodes lesen
- **Komplett-Scan:** Assistent durch Start → Leerlauf → Drehzahl → Fahrt → Diagnose, mit
  Warmlauf-Hinweis, Drehzahl-Zielband, Fortschritt und „Phase beenden“
- **Berichte:** alle Scans, Bericht/CSV öffnen, KI-Diagnose per Klick
- **Logbuch** und **Einstellungen** (Fahrzeug, hell/dunkel)

Die Seite ist nur auf deinem Rechner erreichbar (127.0.0.1) und braucht kein Internet – nur die
KI-Diagnose geht online zu Claude. Andere Webseiten können keine Aktionen auslösen.

---

### Was das Cockpit alles kann

| Bereich | Funktion |
|---|---|
| **Cockpit** | Verbinden, Live-Instrumente, Fehlercodes, **Fahrt-Logger & DPF-Wächter**, **Batterie-Test** |
| **Komplett-Scan** | Assistent: Start → Leerlauf → Drehzahl → Fahrt → KI-Diagnose |
| **DPF** | Regenerationen (abgeschlossen/abgebrochen), Ø Abstand, km seit der letzten, Kurzstrecken-Anteil, alle Fahrten |
| **Berichte** | Bericht, **Werkstatt-Unterlagen** (druckbar/PDF), CSV, Diagnose per Klick |
| **Fragen** | **Rückfragen an Claude** – kennt Scan, Diagnose, Verlauf, Logbuch, Wartung, DPF |
| **Logbuch** | Einträge + **Wartungs-Erinnerungen** (Intervalle anpassbar) |
| **Einstellungen** | Fahrzeug, Handy-Modus, Datenschutz, **Backup herunterladen**, hell/dunkel |

#### DPF-Regenerations-Wächter
Vor dem Losfahren im Cockpit **„Fahrt starten“** (oder im Terminal `open-mechanic drive`). Während der
Fahrt erkennt open-mechanic Regenerationen – über den genormten Status des Steuergeräts oder, falls
das Auto ihn nicht meldet, über die Abgas-/DPF-Temperatur (dann „vermutet“). Läuft eine Regeneration,
erscheint ein roter Hinweis: **Motor nicht abstellen, gleichmäßig weiterfahren.** Wird sie unterbrochen
(Motor aus oder nach kurzer Zeit ohne Beladungsabbau), zählt sie als **abgebrochen**. Die Aufzeichnung
endet automatisch, wenn der Motor eine Minute aus ist. Auswertung: Bereich **DPF** oder `open-mechanic regen`.

> Bedienung während der Fahrt: nur vor dem Losfahren starten, nicht während der Fahrt am Laptop/Handy tippen.

#### Batterie-Test
Cockpit → Batterie-Test (oder `open-mechanic battery`): **Ruhespannung** (Motor aus), **Anlassen**
(Messung starten, dann Motor starten) und **Ladespannung** (Motor läuft). Mit Bewertung; gespeicherte
Ergebnisse fließen in die Diagnose ein. Hinweis: über WLAN/Bluetooth wird nur einige Male pro Sekunde
gemessen – der Anlass-Wert ist ein Richtwert.

#### Wartungs-Erinnerungen
Intervalle (km und/oder Monate) unter **Logbuch → Intervalle anpassen**. „Zuletzt erledigt“ kommt aus
dem Logbuch (über Stichwörter, z. B. „ölwechsel“), der km-Stand aus Profil, Scans oder Fahrten.
Fällige Arbeiten erscheinen oben im Cockpit. Terminal: `open-mechanic service`.

#### Werkstatt-Unterlagen
Berichte → **Werkstatt** (oder `open-mechanic report --werkstatt`): eine A4-Seite mit Fahrzeug,
Symptomen, Fehlercodes mit Erklärung, Befund, **Prüfwünschen**, **Fragen an die Werkstatt** und
„**Vor einem Teiletausch bitte klären**“ – über „Drucken / als PDF speichern“.

#### Handy als Anzeige
`open-mechanic serve --lan` (bzw. `Start-Mac.command --lan` / `Start-Windows.bat --lan`) zeigt einen
Link mit Zugangscode. Den Link auf dem Handy öffnen – Handy und Laptop müssen im selben WLAN sein
(z. B. beide im WLAN des OBD-Dongles). Ohne Code ist das Cockpit für andere Geräte gesperrt.
**Nur in vertrauenswürdigen WLANs nutzen**, nie in öffentlichen.

#### Mehrere Fahrzeuge
Im Cockpit oben im Hero das Fahrzeug wählen oder **„+ Fahrzeug“** anlegen. Jedes Auto hat eigene
Scans, Logbuch, DPF-Statistik, Wartung und Sensor-Pakete. Ein Wechsel ist nur möglich, wenn kein
Scan/keine Aufzeichnung läuft. Terminal: `open-mechanic vehicles` (`add "Name"`, `use ID`, `delete ID`).
Benutzer-Einstellungen (KI-Kosten, Benachrichtigungen, Automatik) gelten für alle Fahrzeuge.

#### Fahrt-Logger ohne Knopfdruck
Einstellungen → **Automatik**: Solange das Cockpit läuft, verbindet sich open-mechanic selbst mit dem
zuletzt genutzten Adapter und startet die Aufzeichnung, sobald der Motor läuft (nur lesend). Dafür
`Start-Mac.command`/`Start-Windows.bat` laufen lassen, z. B. beim Anmelden automatisch starten.

#### Regenerations-Vorhersage, Verbrauch und Fahrstil
Bereich **DPF**: „nächste Regeneration in ~X km“ (aus dem Beladungsverlauf des Steuergeräts bzw. dem
bisherigen Abstand; mit Angabe der Sicherheit – es bleibt eine **Schätzung**), Ø Verbrauch (nur wenn das
Auto den Kraftstoffverbrauch meldet), Fahrstil (harte Beschleunigung/Bremsung, hohe Drehzahl,
Leerlauf) und DPF-Schonung (Kurzstrecken, abgebrochene Regenerationen) mit Hinweisen. Bei „bald“
erscheint oben im Cockpit ein Hinweis.

#### Fehlercode-Verlauf
**Logbuch → Fehlercode-Verlauf** (Terminal: `open-mechanic dtc-history`): pro Code erstmals gesehen,
zuletzt gesehen, wann verschwunden und wie oft wiedergekommen – hilft bei sporadischen Fehlern. Jede
Auslesung (Scan, „Fehlercodes lesen“) wird festgehalten.

#### KI-Kosten
Einstellungen → **KI-Kosten**: Verbrauch des Monats, Aufrufe, optionales **Monatslimit** (dann werden
Diagnose/Fragen/Sensor-Suche blockiert). Vor jeder Diagnose steht die geschätzte Spanne. Terminal:
`open-mechanic usage [--limit 5]`. Preise sind Listenpreise (USD); maßgeblich ist die Abrechnung in
der Anthropic-Konsole.

#### Benachrichtigungen
Einstellungen → **Benachrichtigungen**: Hinweis auf dem Rechner (macOS/Windows/Linux) und/oder E-Mail
bei fälligen Wartungen und abgebrochenen DPF-Regenerationen, je Meldung höchstens einmal pro Woche.
Das E-Mail-Passwort steht nur in der `.env` (`OM_SMTP_PASSWORD`). Läuft das Cockpit nicht,
kann `open-mechanic remind` per Aufgabenplanung/cron/launchd aufgerufen werden
(`open-mechanic remind --test` sendet eine Testnachricht). *Windows-Hinweise sind ungetestet.*

#### Sensor-Suche mit Claude
Einstellungen → **Sensor-Suche**: Fahrzeug genau (mit Motorcode) eintragen → „Vorschläge holen“ →
„Am Auto testen“ → plausible Werte auswählen → speichern. Claude kennt nicht jedes Auto und kann sich
irren, deshalb sind die Vorschläge **ungeprüft**: open-mechanic prüft jede Antwort am Auto (Identifier
wird zurückgemeldet, Formel rechnet, Wert im plausiblen Bereich) – ob der Wert *inhaltlich* stimmt,
solltest du mit einer zweiten Quelle (z. B. deiner bisherigen OBD-App) vergleichen. Gesendet werden
ausschließlich lesende Anfragen (Dienst 0x22).

#### Datenschutz & Backup
- An Claude geht die VIN standardmäßig **nur gekürzt** (Hersteller/Modell/Werk, ohne Seriennummer).
  Komplett senden: `OM_SEND_FULL_VIN=true` in der `.env`.
- Alle Daten liegen nur lokal in `local_data/`. Backup: Einstellungen → „Backup herunterladen“ oder
  `open-mechanic backup`; wiederherstellen mit `open-mechanic restore DATEI.zip`. Die `.env` mit dem
  API-Schlüssel ist nie im Backup.

---

## 1. Installation

```bash
# Python 3.11+ (falls noch nicht vorhanden)
brew install python@3.12

cd open-mechanic
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,api]"

cp .env.example .env
```

In der `.env` mindestens den API-Schlüssel eintragen:

```
ANTHROPIC_API_KEY=sk-ant-...
```

Alles andere ist optional (Sprache, Einheiten, Währung, Modell – siehe `.env.example`).

---

### Selbsttest

```bash
open-mechanic check                 # Python, Pakete, Claude-API-Schlüssel, USB/WLAN-Adapter
open-mechanic check --live          # zusätzlich am Auto: Drehzahl + Spannung lesen
open-mechanic check --ble           # zusätzlich Bluetooth-LE-Adapter suchen
```

Der API-Test nutzt einen kostenlosen Token-Zähl-Aufruf. Er prüft Schlüssel, Modell und das
Diagnose-Schema direkt bei Anthropic, ohne eine kostenpflichtige Antwort zu erzeugen.

---

## 2. Adapter verbinden

open-mechanic sucht den Adapter automatisch in dieser Reihenfolge:

1. **USB-Adapter** (z. B. OBDLink EX/SX, ELM327-USB mit FTDI, CH340, CP210x)
2. **WLAN-ELM327-Dongle** unter den üblichen Adressen (`192.168.0.10:35000`, `192.168.4.1:35000`, …)

| Adapter | Was tun |
|---|---|
| **USB** (empfohlen) | Mit USB-C-auf-USB-A-Adapter anstecken. Nichts konfigurieren. |
| **WLAN-Dongle** | Mac mit dem WLAN des Dongles verbinden (z. B. „WiFi_OBDII“). Optional `OBD_PORT=wifi` oder die genaue Adresse `OBD_PORT=192.168.0.10:35000`. |
| **Bluetooth LE** (z. B. OBDLink CX, Vgate iCar Pro BLE) | `pip install -e ".[ble]"`, dann `open-mechanic ble-scan` und `OBD_PORT=ble` (erstes OBD-Gerät) oder `--port "ble://OBDLink CX"`. Das WLAN bleibt frei, also Internet und Auslesen gleichzeitig. Beim ersten Mal fragt macOS nach der Bluetooth-Erlaubnis für das Terminal. |
| **Ohne Auto testen** | `--port sim://healthy`, `sim://dpf` (verstopfter DPF) oder `sim://lean` (mageres Gemisch) |

> **WLAN-Dongle und Internet:** Solange der Mac im Dongle-WLAN ist, hat er meist kein
> Internet. Kein Problem: der Scan wird gespeichert und du wertest ihn später aus
> (siehe Abschnitt 4).

Verbindung testen:

```bash
open-mechanic dtcs            # Fehlercodes lesen
open-mechanic sensors         # Live-Werte
```

---

## 3. Komplett-Scan

Zuerst einmal das Fahrzeug anlegen (Baujahr, Marke, Modell, km-Stand):

```bash
open-mechanic profile
```

Dann:

```bash
open-mechanic scan
```

Ablauf:

1. Alle unterstützten Sensoren werden automatisch gefunden – Standard-PIDs,
   erweiterte Standard-PIDs (DPF-Druck/-Temperatur, Abgastemperatur, Ladedruck,
   NOx, Regenerationsstatus, Kilometerstand) und deine eigenen Sensor-Pakete.
   Es gibt **kein Limit** wie „max. 25 Sensoren“ – ein Durchlauf dauert bei vielen
   Sensoren nur etwas länger.
2. Fehlercodes, Readiness-Monitore, Freeze-Frame, VIN und die **Mode-06-Prüfergebnisse**
   werden gelesen. Mode 06 enthält die Selbsttests des Motorsteuergeräts (Katalysator,
   Lambdasonden, AGR, Partikelfilter …) mit Grenzwerten. Tests knapp an der Grenze sind ein
   Frühwarnzeichen, noch bevor die Motorkontrollleuchte angeht (nur bei CAN-Fahrzeugen).
3. Drei Phasen, jeweils mit Anleitung und Enter zum Starten (`s` = überspringen):

   | Phase | Was du machst | Standarddauer |
   |---|---|---|
   | **Leerlauf** | Motor warm, Gang raus, kein Gas | 45 s |
   | **Erhöhte Drehzahl** | Im Stand ca. 2500 U/min halten (Diesel 2000–2500) | 45 s |
   | **Fahrt** | Normal fahren – **nicht auf den Bildschirm schauen** | 180 s |

   `Ctrl-C` beendet eine Phase vorzeitig, die bis dahin gemessenen Daten bleiben erhalten.
4. Pro Sensor werden Minimum, Durchschnitt und Maximum gespeichert, dazu Plausibilitäts-
   Hinweise (z. B. „Motor noch kalt“, „Drehzahl nicht im Zielbereich“).
5. Wenn Internet da ist, wertet Claude alles direkt aus.

Nützliche Optionen:

```bash
open-mechanic scan --phases idle,revved              # ohne Fahrt
open-mechanic scan --duration 60 --drive-duration 300
open-mechanic scan --notes "ruckelt beim Beschleunigen ab 2000 U/min"
open-mechanic scan --no-ai                           # nur aufzeichnen
open-mechanic scan --warmup                          # vor dem Leerlauf auf warmen Motor warten
open-mechanic scan --port sim://dpf --yes            # Demo ohne Auto
```

> **Sicherheit:** Die Fahrt-Phase läuft im Hintergrund. Bediene den Laptop nie während
> der Fahrt – am besten fährt jemand anderes oder du startest die Phase vor dem Losfahren.

---

## 4. Auswerten – sofort oder später

```bash
open-mechanic diagnose                    # letzten Scan auswerten
open-mechanic diagnose --notes "Symptome…"
open-mechanic diagnose --file local_data/scans/scan-20261108-114322.json
open-mechanic diagnose --cached           # gespeicherte Diagnose nochmal anzeigen
open-mechanic scans                       # alle Scans auflisten
open-mechanic export                      # Rohdaten des letzten Scans als CSV (Excel/Numbers)
```

Claude bekommt **alle** Messwerte aller Phasen und filtert selbst:

- auffällige / relevante Werte mit Bewertung (normal / auffällig / kritisch)
- Vergleich der Phasen (z. B. DPF-Differenzdruck steigt unter Last zu stark)
- mögliche Ursachen, Reparaturschritte, Kosten in Euro, Dringlichkeit
- welche herstellerspezifischen Werte zusätzlich ausgelesen werden sollten

Die Diagnose wird im Scan gespeichert (`local_data/scans/*.json`).

---

## 5. Herstellerspezifische Sensoren (Sensor-Pakete)

Werte wie **DPF-Rußmasse**, Aschebeladung, km seit letzter Regeneration oder AdBlue-Füllstand
sind nicht genormt – jeder Hersteller hat eigene „Mode 22“-PIDs. Deine OBD-App kennt sie,
weil sie eigene Listen pro Marke mitbringt.

So fügst du sie hinzu:

1. `docs/examples/sensor-pack-beispiel.json` nach `local_data/pid_packs/mein-auto.json` kopieren.
2. Die echten Werte für dein Fahrzeug eintragen:
   - `header`: Steuergerät (Motor meist `7E0`)
   - `mode`: meist `22`
   - `pid`: z. B. `114F` (Hex)
   - `formula`: Rechenformel aus den Antwort-Bytes `A`, `B`, `C`, … – erlaubt sind
     `+ - * / // % & | << >>`, Klammern und `min`, `max`, `abs`, `signed8`, `signed16`
   - `unit`: Einheit für die Anzeige
   Zum Ausprobieren einer PID (z. B. aus einem Forum) – zeigt die Rohbytes und rechnet die Formel:

   ```bash
   open-mechanic pid-test --pid 114F --formula "(A*256+B)/100"
   open-mechanic pid-test --header 7E1 --pid 1940            # anderes Steuergerät
   ```
3. Beim nächsten `open-mechanic scan` werden die Sensoren automatisch getestet und – wenn das
   Auto antwortet – mit ausgelesen und an Claude übergeben.

Sensoren, auf die das Auto nicht antwortet, werden einfach übersprungen.

---

## 6. Verlauf, Bericht für die Werkstatt, Claude-App

**Verlauf / Verschleiß:** Mach z. B. alle paar Wochen einen Scan. Dann zeigt

```bash
open-mechanic compare
```

was sich verändert hat (z. B. DPF-Differenzdruck +40 %). Bei `open-mechanic diagnose` wird
der vorherige Scan desselben Autos automatisch mitgeschickt, sodass Claude Trends erkennt.

**Wartungs-Logbuch:** Trag Wartungen und Reparaturen ein. Claude bekommt sie bei jeder Diagnose
mit (z. B. „DPF vor 8.000 km gereinigt“), und sie stehen im HTML-Bericht.

```bash
open-mechanic logbook "DPF gereinigt" --km 182000 --date 2026-09-01 --cost 350
open-mechanic logbook "Ölwechsel 5W-30" --km 185500
open-mechanic logbook                      # anzeigen
```

**Schneller verbinden:** Beim ersten Verbinden erkennt open-mechanic das Protokoll automatisch
(bis ~30 s) und merkt es sich pro Adapter. Danach geht es sofort.

**Weboberfläche:** Alle Scans im Browser, mit Berichten, CSV-Download und den Veränderungen
seit dem vorletzten Scan:

```bash
open-mechanic serve --open        # http://127.0.0.1:8765 (nur lokal erreichbar)
```

**Verlaufs-Diagramme:** Sobald es mindestens zwei Scans desselben Autos gibt, zeigen Bericht und
Weboberfläche den Verlauf von DPF-Differenzdruck, Regenerations-Trigger, Strecke zwischen
Regenerationen, Ladedruck, Gemischanpassung und Bordspannung, jeweils aus der aussagekräftigsten
Phase. Ein Scan alle paar Wochen reicht.

**HTML-Bericht** (zum Ansehen oder für die Werkstatt, hell und dunkel):

```bash
open-mechanic report --open
```

**In der Claude-Desktop-App nutzen (MCP):**

```bash
pip install -e ".[mcp]"
```

Dann in `~/Library/Application Support/Claude/claude_desktop_config.json` eintragen
(Pfade anpassen) und die Claude-App neu starten:

```json
{
  "mcpServers": {
    "open-mechanic": {
      "command": "/Users/DU/open-mechanic/.venv/bin/open-mechanic-mcp",
      "env": { "OM_DATA_DIR": "/Users/DU/open-mechanic" }
    }
  }
}
```

Danach kannst du in der Claude-App fragen, z. B. „Wie hat sich mein DPF seit dem letzten
Scan entwickelt?“ oder – am Auto – „Lies jetzt die Fehlercodes“. Alle Werkzeuge sind
nur lesend.

---

## 7. Fehlersuche

| Problem | Lösung |
|---|---|
| „Keine Verbindung zum OBD-Adapter“ | Zündung an? USB: `ls /dev/cu.*` – taucht `usbserial` auf? WLAN: ist der Mac im Dongle-WLAN? |
| Verbindung dauert ~30 s | `OBD_PROTOCOL=6` in `.env` (CAN 11/500, fast alle Autos ab ca. 2008) |
| „Keine Verbindung zur Claude API“ | Mac hängt noch im Dongle-WLAN → WLAN wechseln, `open-mechanic diagnose` |
| Sehr wenige Sensoren gefunden | Normal bei manchen Herstellern – Sensor-Paket ergänzen (Abschnitt 5) |
| Werte unplausibel | Simulator zum Vergleich: `open-mechanic scan --port sim://healthy --yes` |

---

## 8. Lizenz-Hinweis

open-mechanic steht unter der MIT-Lizenz (Original: speed785/open-mechanic). Private Nutzung
und Weiterentwicklung sind erlaubt; bei Weitergabe den `LICENSE`-Text beilegen.
Die Bibliothek `python-obd` steht unter GPL-2.0.
