# GroupAlarm API für Home Assistant

Home-Assistant-Integration (HACS), Fork von `GamingonTour1/ha-groupalarm-api`. Hauptzweig ist `master`.

**Dieses Repository ist öffentlich.** Keine Zugangsdaten, Adressen, Namen, Organisationen oder echten Alarminhalte in Code, Tests, Commits oder Texte schreiben.

## Prüfen

Braucht Python 3.13 (siehe `requirements_test.txt`):

```bash
pip install -r requirements_test.txt ruff
python -m pytest -q
ruff check .
```

GitHub prüft zusätzlich mit hassfest und HACS.

## Worauf es ankommt

- Alarme dürfen nie verloren gehen oder auf etwas anderes warten. Termine, Details und einzelne Organisationen dürfen die Alarmabfrage nicht aufhalten.
- `selfFeedback` ist erst gültig, wenn `detailsLoaded` am Alarmsensor wahr ist. Automationen des Nutzers verlassen sich darauf.
- Nie die echte GroupAlarm-Schnittstelle ansprechen und keine echten Alarme oder Rückmeldungen auslösen. Die Tests simulieren sie.
- Jede Fehlerbehebung bekommt einen Test.

## Veröffentlichen

Version in `custom_components/groupalarm/manifest.json` erhöhen. Das Release mit dem Tag `vX.Y.Z` veröffentlicht der Nutzer selbst auf GitHub, danach Update über HACS und Neustart.
