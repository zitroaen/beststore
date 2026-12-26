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

## Aus dem Marketplace übernehmen

Ist ein Repository schon über den Marketplace installiert, füge es im Best Store einfach hinzu und bestätige die Übernahme. **Vorher im Marketplace nichts löschen:** Dort müssten bei einer Integration erst alle Einträge entfernt werden, und damit gingen ihre Einstellungen verloren.

Bei der Übernahme wechselt nur die Verwaltung. Version, Dateien, Einträge, Entitäten und Einstellungen einer Integration bleiben unverändert, nichts wird neu gestartet und nichts aktualisiert. Bei Karten wird die Datei kopiert und die Dashboard-Ressource umgestellt. Die alte Datei unter `www/community` bleibt liegen.

Die Update-Entität des Marketplace verschwindet, Best Store legt eine eigene an. Automationen, die die alte verwenden, müssen angepasst werden. Klappt die Übergabe nicht, bleibt der Marketplace zuständig.

## Mitteilungen

Unter **Best Store → Zahnrad am GitHub-Konto** wählst du, wobei eine Mitteilung kommt (automatisch aktualisiert, Neustart nötig, automatisches Update fehlgeschlagen, von Hand geändert) und wohin sie geht (Glocke in Home Assistant, einzelne Handys).

Abschalten geht für alles mit dem Schalter „Mitteilungen“ am Konto oder für ein einzelnes Repository in dessen Einstellungen.

## Versionsverlauf

Jedes Repository hat einen Sensor „Versionsverlauf“. Sein Zustand ist die installierte Version, der Verlauf in Home Assistant zeigt also die Zeitleiste. Im Attribut `history` stehen die letzten 30 Vorgänge mit Zeit, vorheriger Version, Auslöser und Ergebnis, auch fehlgeschlagene. Als Tabelle in einer Markdown-Karte (Entität anpassen):

```
| Wann | Version | Vorher | Auslöser | Ergebnis |
|---|---|---|---|---|
{% for h in state_attr('sensor.bestboilercard_versionsverlauf', 'history') -%}
| {{ as_timestamp(h.time) | timestamp_custom('%d.%m.%Y %H:%M') if h.time else '–' }} | {{ h.version }} | {{ h['from'] or '–' }} | {{ {'auto': 'automatisch', 'manual': 'von Hand', 'rollback': 'zurückgesetzt', 'first': 'erste Installation', 'known': 'vor 0.2.0'}[h.how] }} | {{ {'live': 'aktiv', 'restart': 'nach Neustart', 'failed': 'fehlgeschlagen'}[h.result] }} |
{% endfor %}
```

Für Automationen gibt es außerdem das Ereignis `best_store_version_changed`.

Wer bei eingeschalteter Automatik bewusst auf eine ältere Version geht, bleibt dort, bis etwas Neueres als die übersprungene Version erscheint.

## Gut zu wissen

- Karten liegen wie üblich unter `/local/`. Wer dein Home Assistant erreicht und die genaue Adresse kennt, kann die Datei ohne Anmeldung laden. Keine Geheimnisse in Karten schreiben.
- Die Anmeldung liegt in Home Assistant und damit in dessen Backups.
- Hat eine neue Version ihre eigenen Daten umgebaut, stellt der Rücksprung nur den Code und die Einträge wieder her, nicht diese Daten.
- Private Repositories brauchen Releases oder einen Branch. Ohne Release gilt der neueste Stand des Standard-Branches.
