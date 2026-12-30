# HA GroupAlarm API

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/GamingonTour1/ha-groupalarm-api?style=for-the-badge&color=green)](https://github.com/GamingonTour1/ha-groupalarm-api/releases)
[![GitHub Stars](https://img.shields.io/github/stars/GamingonTour1/ha-groupalarm-api?style=for-the-badge&color=yellow)](https://github.com/GamingonTour1/ha-groupalarm-api/stargazers)
[![License](https://img.shields.io/badge/License-Proprietary-red?style=for-the-badge)](LICENSE)

Eine Home Assistant Integration für die **GroupAlarm API**, um Alarme, Einsätze, Termine und Rückmeldungen direkt in Home Assistant zu integrieren.

--- 
## 🌍 Languages

- 🇩🇪 Deutsch
- 🇬🇧 English (README coming soon...)
- 🇫🇷 Français (README coming soon...)

---

## ⚡ Features

- 🔔 Abruf von aktuellen GroupAlarm Einsätzen (Alarme)
- 📅 Kalender-Integration für Termine (optional aktivierbar)
- 📡 Automatische Aktualisierung via DataUpdateCoordinator (Polling)
- 🧠 Zentrale Verarbeitung aller Organisationsdaten
- 🔁 Binary Sensor für aktiven Alarmstatus
- ✅ Alarme direkt aus Home Assistant zu- oder absagen (Buttons + Aktion)
- 🧾 Vollständige Alarmdetails (Message, Event, Feedback, Resources)
- 👤 Unterstützung mehrerer Organisationen
- ⚙️ Konfiguration via UI (Config Flow + Options Flow)
- ⏱️ Einstellbarer Scan-Intervall (Polling Rate)
- 📆 Einstellbare Termin-Vorschau (Lookahead Days)
- 🚀 HACS kompatibel

---

## ⚙️ Installation

### HACS (empfohlen)

1. HACS → **Integrationen**
2. Menü → **Custom Repository hinzufügen**
3. Repository URL einfügen: https://github.com/GamingonTour1/ha-groupalarm-api
4. Kategorie: **Integration**
5. Integration installieren
6. Home Assistant neu starten

---

## 🔧 Konfiguration

Nach der Installation:

**Einstellungen → Geräte & Dienste → Integration hinzufügen**

Du benötigst:

- 🔑 API Token (GroupAlarm Personal Access Token)
- 🏢 Mitglied einer Organisation in GroupAlarm

1. Lege einen beliebigen Namen fest und füge deinen API Token ein. Falls du deinen Terminkalender von GroupAlarm in Homeassistant integrieren möchtest, dann kannst du ihn unten mit der Checkbox aktivieren.
<p align="center">
  <img src="img/setup.png" width="500"><br>
  <em>Einrichtung Schritt 1</em>
</p>

2. Wähle die Organisationen aus, welche du in GroupAlarm integrieren möchtest
<p align="center">
  <img src="img/setup2.png" width="500"><br>
  <em>Einrichtung Schritt 2</em>
</p>
3. Fertig! :D

---

## ⚙️ Optionen (nachträglich änderbar)

Nach der Einrichtung kannst du die Integration jederzeit über  
**„Gerät → Konfigurieren“** anpassen.

### Verfügbare Optionen:

- 🏢 Organisationen hinzufügen/entfernen
- 📅 Kalender aktivieren/deaktivieren
- ⏱️ Scan Intervall (Polling) ändern
- 📆 Termin-Vorschau (Lookahead Tage) ändern
- 🚀 Zweiter Alarmierungsweg: Intervall in Sekunden (Standard 3, 0 = aus)

<p align="center">
  <img src="img/options.png" width="400"><br>
  <em>Verfügbare Optionen</em>
</p>

⚠️ Änderungen werden automatisch übernommen (kein Neustart notwendig).

---

## 🔑 API-Token in GroupAlarm erstellen

### 1️⃣ GroupAlarm öffnen und anmelden
👉 https://app.groupalarm.com

### 2️⃣ Profil öffnen
Profilbild → **Profil**

<p align="center">
  <img src="img/profile.png" width="500"><br>
  <em>Profil öffnen</em>
</p>

### 3️⃣ API-Schlüssel erstellen
- Tab **Sicherheit**
- API-Schlüssel erstellen

<p align="center">
  <img src="img/api-key.png" width="500"><br>
  <em>API-Schlüssel erstellen</em>
</p>

- Namen vergeben (z. B. Home Assistant)
- Token kopieren

⚠️ Der Token wird nur einmal angezeigt.

---

## 📊 Entitäten

Jede ausgewählte Organisation ist ein eigenes Gerät. Die Entitätsnamen werden in der Sprache von Home Assistant
angezeigt (z. B. „Feuerwehr Rodenberg Letzter Alarm“). Die Entitäts-IDs in den Tabellen sind Beispiele: `ORGNAME`
ist der Name deiner Organisation, und je nach Sprache und Home-Assistant-Version kann auch der hintere Teil anders
lauten (z. B. `sensor.ORGNAME_letzter_alarm`). Die echten IDs stehen unter **Einstellungen → Geräte & Dienste →
GroupAlarm → Entitäten**. Bei einem Update ändern sie sich nicht. Intern hängen die Entitäten an der Organisations-ID statt am Namen: Wird eine Organisation in
GroupAlarm umbenannt, entstehen keine neuen Entitäten. Ältere Installationen werden beim ersten Start von 2.4.0
automatisch umgestellt, Bereiche, Labels und Dashboards bleiben erhalten.

### 🧠 Sensor

| Entity                        | Beschreibung |
|-------------------------------|-------------|
| `sensor.ORGNAME_latest_alarm` | Hauptsensor mit Alarmdaten |

**Attribute:**
- message
- event
- creator
- start/endDate
- alarmResources
- optionalContent
- feedback
- selfFeedback
- detailsLoaded (`false`: bisher ist nur die Alarmliste bekannt, siehe unten)

Ein neuer Alarm wartet höchstens 3 Sekunden auf seine Details. Antwortet GroupAlarm bis dahin nicht oder mit einem
Fehler, erscheint er trotzdem mit den Daten der Alarmliste. Dann ist `detailsLoaded` `false` und `selfFeedback.state`
steht auf `UNKNOWN`, bis die Details da sind. Automationen, die nur bei eigener Alarmierung reagieren sollen, warten
deshalb kurz darauf:

```yaml
- wait_template: "{{ state_attr('sensor.ORGNAME_latest_alarm', 'detailsLoaded') }}"
  timeout: "00:00:10"
```

---

### 🔁 Binary Sensor

| Entity                         | Beschreibung |
|--------------------------------|-------------|
| `binary_sensor.ORGNAME_active` | Zeigt ob aktuell ein Alarm aktiv ist |

---

### ✅ Buttons

| Entity                                | Beschreibung |
|---------------------------------------|-------------|
| `button.ORGNAME_accept_alarm`         | Sagt den letzten Alarm zu |
| `button.ORGNAME_decline_alarm`        | Sagt den letzten Alarm ab |

Die Buttons sind nur verfügbar, solange der letzte Alarm aktiv ist und du noch keine Rückmeldung gegeben hast
(GroupAlarm erlaubt keine Änderung einer Rückmeldung).

---

### 📅 Kalender (optional)

| Entity             | Beschreibung |
|--------------------|-------------|
| `calendar.groupalarm_HUBNAME` | Termine aller ausgewählten Organisationen |

---

## ✅ Alarm zu- oder absagen

Rückmeldungen werden im Namen des Token-Inhabers gesendet. GroupAlarm verlangt dafür ein App-Gerät:
verwendet wird das Hauptgerät deines Kontos (die GroupAlarm-App muss also auf mindestens einem Handy eingerichtet sein).

Neben den Buttons gibt es die Aktion `groupalarm.send_alarm_feedback`:

```yaml
action: groupalarm.send_alarm_feedback
data:
  entity_id: sensor.ORGNAME_latest_alarm  # beantwortet den letzten Alarm dieser Organisation
  response: true                          # true = Zusage, false = Absage
  duration: 5                             # optional: Eintreffzeit in Minuten
  distance: 3                             # optional: Entfernung in km
  comment: "Komme direkt zum Gerätehaus"  # optional, max. 100 Zeichen
```

Nur mit `entity_id` geht die Antwort an den Alarm, den der Sensor gerade zeigt. Startet eine Automation über das
Ereignis `groupalarm_new_alarm`, kann das noch der vorige Alarm sein. Dort deshalb **beides** angeben:

```yaml
triggers:
  - trigger: event
    event_type: groupalarm_new_alarm
    event_data:
      organization_id: 12345
actions:
  - action: groupalarm.send_alarm_feedback
    data:
      entity_id: sensor.ORGNAME_latest_alarm
      alarm_id: "{{ trigger.event.data.alarm_id }}"
      response: true
```

Eine `alarm_id` ohne `entity_id` reicht, solange nur ein GroupAlarm-Konto eingerichtet ist.

Mit `response_variable` liefert die Aktion das Ergebnis zurück, statt bei einem Fehler abzubrechen:

```yaml
action: groupalarm.send_alarm_feedback
data:
  entity_id: sensor.ORGNAME_latest_alarm
  response: true
response_variable: rueckmeldung
# rueckmeldung.result: sent | already_answered | alarm_closed | error | no_alarm
# rueckmeldung.success, rueckmeldung.message, rueckmeldung.alarm_id
```

---

## 🚨 Ereignis `groupalarm_new_alarm`

Bei jedem neuen, laufenden Alarm einer ausgewählten Organisation feuert die Integration genau einmal das Ereignis
`groupalarm_new_alarm`. Es eignet sich als Auslöser für Automationen:

```yaml
triggers:
  - trigger: event
    event_type: groupalarm_new_alarm
    event_data:
      organization_id: 12345
```

Daten: `alarm_id`, `organization_id`, `organization_name`, `keyword` (Stichwort), `message`, `what3words`, `alarm_groups`,
`start_date`, `source` (`alarmed` = zweiter Alarmierungsweg, `alarm_list` = normale Abfrage).

Die Integration merkt sich die bekannten Alarme. Beginnt ein Alarm, während Home Assistant oder die Integration neu
startet, kommt das Ereignis nach dem Start nach, sofern der Alarm noch läuft und höchstens 15 Minuten alt ist. Ein
schon gemeldeter Alarm löst nach einem Neustart kein zweites Ereignis aus. Bei der ersten Einrichtung und bei einer neu
ausgewählten Organisation gelten laufende Alarme als bekannt.

---

## ✅ Ereignis `groupalarm_own_feedback`

Sobald deine eigene Zu- oder Absage bei einem laufenden Alarm in GroupAlarm steht, feuert die Integration einmal das
Ereignis `groupalarm_own_feedback`, egal ob du in der App, über Home Assistant oder anderswo geantwortet hast.

Die Sensoren zeigen nur den neuesten Alarm. Das Ereignis kommt auch für andere laufende Alarme, die höchstens eine
Stunde alt sind, z. B. wenn die Leitstelle denselben Alarm doppelt auslöst. Je Organisation werden dafür höchstens drei
weitere Alarme abgefragt, und nur solange dort noch keine Antwort von dir steht (doppelte Alarme bis zum Alarmende).

Daten: `alarm_id`, `organization_id`, `organization_name`, `response` (`true` = Zusage, `false` = Absage), `keyword`,
`message`, `start_date`, `latest` (`true` = der Alarm, den die Sensoren zeigen).

Antworten, die beim Start von Home Assistant schon vorliegen, lösen kein Ereignis aus.

---

## 👥 Doppelte Alarme: Antworten zusammenzählen

Löst die Leitstelle denselben Alarm doppelt aus, verteilen sich die Antworten auf beide Alarme. Das Attribut
`combinedFeedbackSummary` am Latest-Alarm-Sensor zählt sie zusammen (`positive`, `negative`, `waiting`). Jedes Mitglied
zählt einmal: Eine Antwort geht vor „offen“, und bei zwei verschiedenen Antworten zählt die spätere.
`feedbackSummary` enthält weiter nur den neuesten Alarm.

Als doppelt gelten Alarme einer Organisation mit gleichem Stichwort und gleichem Text (ohne Datum und Uhrzeit), die
höchstens eine Minute auseinander liegen. Ohne doppelten Alarm sind beide Attribute gleich.

---

## 📍 what3words

Steht im Alarmtext eine what3words-Adresse (z. B. `///tisch.lampe.wald` oder `W3W: tisch.lampe.wald`), liefert der
Latest-Alarm-Sensor sie als Attribut `what3words` und als Link `what3wordsUrl` (`https://w3w.co/…`, öffnet App oder Karte).
Eine Umrechnung in Koordinaten findet nicht statt (dafür wäre ein kostenpflichtiger what3words-API-Schlüssel nötig).

---

## 🚀 Zweiter Alarmierungsweg

Zusätzlich zur normalen Abfrage pro Organisation fragt die Integration mit **einer** Anfrage alle Alarme ab,
in denen du persönlich alarmiert wurdest (`GET /alarms/alarmed`, alle Organisationen). Erkennt dieser Weg einen
neuen Alarm zuerst, feuert er sofort das Ereignis und aktualisiert alle Entitäten. Fehler auf diesem Weg
beeinflussen die Entitäten nicht. Alarme einer Organisation, in denen du nicht alarmiert wurdest, erkennt nur die
normale Abfrage, deshalb laufen beide Wege nebeneinander.

---

## 🩺 Diagnose

Unter **Einstellungen → Geräte & Dienste → GroupAlarm → ⋮ → Diagnose herunterladen** gibt es eine Datei mit dem
Zustand beider Alarmierungswege (ohne Token, ohne Alarmtexte, ohne deinen Kommentar und ohne Daten anderer Mitglieder).

---

## 🔑 Neu anmelden (abgelaufener API-Token)

Lehnt GroupAlarm den API-Token fünfmal hintereinander ab (HTTP 401, z. B. weil der Schlüssel gelöscht wurde), zeigt
Home Assistant unter **Einstellungen → Geräte & Dienste** „Neu konfigurieren / erneut authentifizieren“ an. Dort einen
neuen Token eintragen; Organisationen, Optionen und Entitäten bleiben erhalten. Die Integration fragt währenddessen
höchstens einmal pro Minute weiter und läuft von selbst wieder an, sobald GroupAlarm den Token wieder annimmt. Nur wenn
der Token schon beim Start fünfmal abgelehnt wird, wartet sie auf die neue Anmeldung.

Bei kurzen Aussetzern (bis 2 Minuten) behalten die Entitäten ihren letzten Wert. Fällt nur eine Organisation aus,
laufen die anderen weiter.

Zusätzlich wird einmal das Ereignis `groupalarm_auth_failed` ausgelöst (Daten: `entry_id`, `title`), z. B. für
eine Push-Nachricht:

```yaml
triggers:
  - trigger: event
    event_type: groupalarm_auth_failed
actions:
  - action: notify.mobile_app_mein_iphone
    data:
      title: GroupAlarm
      message: "Login abgelaufen, bitte in Home Assistant neu anmelden"
      data:
        url: /config/integrations/integration/groupalarm
```

---

## ⚙️ Performance & Polling

Die Integration nutzt einen zentralen Coordinator:

- Standard Scan Intervall: **30 Sekunden (konfigurierbar)**
- API Lookahead für Termine: **30 Tage (konfigurierbar)**
- Effiziente Bündelung aller API Requests
- Termine werden im Hintergrund und getrennt von den Alarmen abgefragt. Ein Fehler dort betrifft nur den Kalender, der
  dann die letzten Termine behält.

---

## 🔐 Sicherheit

API Token wird lokal in Home Assistant gespeichert und nicht extern übertragen.

---

## 📄 License

**Proprietary – All rights reserved.**
