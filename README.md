# Best Store

Ein eigener kleiner Marketplace für Home Assistant: installiert und aktualisiert Karten und Integrationen aus **privaten** (und öffentlichen) GitHub-Repositories.

- Mehrere GitHub-Konten oder Tokens, jedes mit eigenen Repositories
- Eine normale Update-Entität pro Repository, mit Versionshinweisen
- Karten werden als Dashboard-Ressource eingetragen, nie mit Neustart
- Integrationen werden im laufenden Betrieb ausgetauscht, wenn das sicher ist
- Startet eine neue Version nicht, kommt die vorige automatisch zurück
- Alte Versionen werden gesichert, ein Knopf holt die vorige zurück

## Installation

Marketplace → ⋮ → Benutzerdefinierte Repositories → dieses Repository, Typ „Integration“. Danach einmal neu starten und unter **Geräte & Dienste** „Best Store“ hinzufügen.

## Anmelden

**Zugriffstoken:** Auf GitHub ein *fine-grained* Token erstellen, nur für die gewünschten Repositories, Berechtigung *Contents: Read-only*.

**Bei GitHub anmelden:** braucht einmalig eine eigene GitHub App (GitHub → Settings → Developer settings → GitHub Apps → New):

1. Name frei wählen, als Homepage zum Beispiel dieses Repository eintragen
2. Webhook → *Active* ausschalten
3. *Enable Device Flow* einschalten
4. Repository permissions → *Contents: Read-only*
5. Client ID kopieren und in Home Assistant eingeben. Sie ist nicht geheim, ein Client Secret wird nicht gebraucht.

Wer die ID fest eintragen will: `GITHUB_CLIENT_ID` und `GITHUB_APP_SLUG` in `const.py`.

## Updates ohne Neustart

Der Store entlädt die Einträge der Integration, lässt sie ihre Daten speichern, entfernt alles, was sie sonst angemeldet hat (Beobachter, Zeitgeber, Webrouten, Befehle, Dienste), vergisst den alten Code und startet die neue Version. Offene Dashboards verbinden sich dabei kurz neu.

Ein Neustart bleibt nötig, wenn die Integration

- in der `configuration.yaml` eingerichtet ist
- kein `async_unload_entry` hat oder sich nicht entladen lässt
- einen eigenen Thread laufen lässt
- eine andere Version eines schon benutzten Python-Pakets braucht
- von einer anderen aktiven Integration gebraucht wird

Dann wird die neue Version abgelegt, und unter **Reparaturen** steht der Grund mit einem Neustart-Knopf. Pro Repository lässt sich auch „Immer erst nach einem Neustart“ einstellen.

Home Assistant sieht diesen Austausch nicht offiziell vor. Passt er nach einem großen Update nicht mehr, fällt der Store auf den Neustart zurück.

## Gut zu wissen

- Karten liegen wie üblich unter `/local/`. Wer dein Home Assistant erreicht und die genaue Adresse kennt, kann die Datei ohne Anmeldung laden. Keine Geheimnisse in Karten schreiben.
- Die Anmeldung liegt in Home Assistant und damit in dessen Backups.
- Hat eine neue Version ihre eigenen Daten umgebaut, stellt der Rücksprung nur den Code und die Einträge wieder her, nicht diese Daten.
- Private Repositories brauchen Releases oder einen Branch. Ohne Release gilt der neueste Stand des Standard-Branches.
