# KI-Modelle mit AutoHedge vergleichen

**Ziel** ist ein fairer Vergleich der Nachrichtenklassifizierung. Alle Modelle sehen dieselbe angenommene Volumenspitze, dieselben Texte in derselben Reihenfolge und dieselbe Aufgabe. AutoHedge bewertet Relevanz, Stimmung und betroffene Kryptowährungen. Die erwarteten Antworten bleiben lokal. Für diesen Test brauchst du weder einen Binance-Zugang noch Live-Daten oder eine Wallet.

## 1. AutoHedge einmal einrichten

In der vorbereiteten Cloud-Umgebung steht der Vergleich auf dem Branch `feature/news-model-comparison` zur Verfügung. Dort genügen diese Befehle im Terminal.

```bash
cd /workspace/AutoHedge
source .venv/bin/activate
autohedge compare --demo
```

Für lokale Ollama-Modelle installierst du AutoHedge am einfachsten **auf demselben Computer wie Ollama**. Die Cloud hat ihr eigenes `localhost`. Ein auf deinem Laptop gestarteter Server ist dort nicht automatisch erreichbar. Lass den Ollama-Port privat.

**Wenn du das ZIP-Paket heruntergeladen hast**, entpacke es und öffne das Terminal im Ordner `AutoHedge`, der die Datei `pyproject.toml` enthält. Überspringe die Befehle `git clone` und `cd AutoHedge`. Beginne direkt mit der virtuellen Umgebung. Verwende Python 3.12.

Für eine frische Kopie mit Git unter Linux oder macOS kannst du so starten.

```bash
git clone --branch feature/news-model-comparison https://github.com/grujoc19/AutoHedge.git
cd AutoHedge
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Unter Windows in PowerShell verwendest du nach dem Klonen und `cd AutoHedge` diese Befehle.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

Falls die Aktivierung in PowerShell gesperrt ist, kannst du direkt `.\.venv\Scripts\python.exe -m pip install -e .` und anschließend `.\.venv\Scripts\autohedge.exe` verwenden. Wenn du bereits eine Kopie hast, prüfe mit `git status` deine lokalen Änderungen und wechsle nach `git fetch origin` mit `git switch feature/news-model-comparison` zum Vergleichsbranch. Nach dem Merge genügt die entsprechende aktuelle Version von `main`.

## 2. Die Auswertung kostenlos kennenlernen

```bash
autohedge compare --demo --format html > demo.html
```

Öffne `demo.html` per Doppelklick im Browser. Aktiviere **Nur Abweichungen und fehlende Antworten**. Bei Fall 4 trifft eine stärkere Bitcoin-Nutzung auf Verkaufsdruck durch Miner. Eine simulierte Antwort wertet die Nachricht als gemischt, die andere als negativ. Die Demo arbeitet ohne Netzwerk und zeigt frei gewählte Beispielantworten. Sie sagt nichts über die Qualität eines echten Modells aus.

## 3. Zwei echte lokale Modelle testen

Installiere [Ollama](https://ollama.com/download) und starte die Anwendung. Falls kein Dienst läuft, öffne ein eigenes Terminal für `ollama serve`. Lade die gewünschten Modelle einmal herunter. Dafür brauchst du Internet und mehrere Gigabyte freien Speicher.

```bash
ollama pull qwen2.5:3b
ollama pull llama3.2:3b
ollama list
```

Nutze den Namen aus `ollama list` und setze für AutoHedge `ollama_chat/` davor. Für einen ersten Versuch reicht eine einzelne eigene Schlagzeile.

```bash
autohedge compare -m ollama_chat/qwen2.5:3b -m ollama_chat/llama3.2:3b --headline "Eine große Börse stoppt nach einem Sicherheitsvorfall vorübergehend BTC-Auszahlungen."
```

Mit `-m` oder `--model` wählst du jedes Modell unabhängig von der normalen Agentenkonfiguration. Wiederhole die Option für weitere Kandidaten. Bei einer eigenen Schlagzeile fehlen Referenzwerte. Vergleiche die vermutete Marktwirkung und die Unsicherheit direkt.

Führe danach die fünf eingebauten Fälle dreimal pro Modell aus.

```bash
autohedge compare -m ollama_chat/qwen2.5:3b -m ollama_chat/llama3.2:3b --repeat 3 --format html > vergleich.html
```

Öffne `vergleich.html` im Browser. Der Lauf umfasst bis zu sechs Klassifizierungsanfragen. Pro Anfrage werden maximal fünf Fälle zusammengefasst. Die Fortschrittsanzeige bleibt im Terminal. Weitere Aufrufe mit `--format json` oder `--format text` führen die Modelle erneut aus. Benutze eigene Dateinamen, da `>` eine vorhandene Datei ersetzt.

## 4. Eigene Referenzfälle bewerten

Kopiere `autohedge/news/examples.json` in eine eigene Datei, etwa `meine-faelle.json`. Lege vor dem Modelltest fest, welche Antworten du als passend bewertest. Das folgende Beispiel zeigt die Struktur.

```json
[
  {
    "title": "Ethereum-Netzwerkgebühren sinken nach erfolgreichem Upgrade",
    "summary": "Transaktionen mit ETH sind für Nutzer günstiger geworden.",
    "expected": {
      "relevance": "high",
      "sentiment": "positive",
      "assets": ["ETH"]
    }
  }
]
```

```bash
autohedge compare --symbol ETHUSDT --cases meine-faelle.json -m ollama_chat/qwen2.5:3b -m ollama_chat/llama3.2:3b --format html > eth.html
```

- Eine UTF-8-JSON-Datei enthält 1–100 Fälle, höchstens 1 MB. Titel dürfen bis zu 300 Zeichen und optionale Zusammenfassungen bis zu 1.200 Zeichen umfassen.
- `expected` ist optional. Fälle ohne Referenz erscheinen im Bericht und zählen nur zur Zahl gültiger Antworten.
- Für `relevance` stehen `high`, `medium`, `low`, `unrelated` und `unknown` zur Verfügung. Bei `sentiment` sind `positive`, `negative`, `neutral`, `mixed` und `unknown` möglich.
- `assets` enthält bis zu zehn unterschiedliche Ticker in Großbuchstaben. Die Reihenfolge spielt keine Rolle. Verwende `[]`, wenn kein Asset erkennbar ist.

## 5. Ergebnisse einordnen

| Spalte | Was du daraus ablesen kannst |
| --- | --- |
| Gültig | Vollständig auswertbare Meldungen im Verhältnis zu allen geplanten Antworten. Ein ungültiges Antwortpaket betrifft alle darin enthaltenen Fälle. |
| Sentiment, Relevanz, Assets | Treffer pro Merkmal über alle geplanten Fälle mit Referenz, einschließlich Wiederholungen. Ausgefallene Antworten erzielen keine Treffer. |
| Alle drei | Nur eine Übereinstimmung in allen drei Merkmalen zählt. Der Freitext zur Wirkung wird separat gelesen. |
| Median | Median der Dauer erfolgreicher Modellanfragen. Eine Anfrage enthält bis zu fünf Fälle. Das Laden des Modells kann die erste Anfrage verlangsamen. |
| USD geschätzt | Summe der erfassten API-Kosten des jeweiligen Vergleichslaufs. Ein Strich steht für fehlende Daten. Lokale Rechenleistung und Strom sind nicht enthalten. |
| Unsicherheit | Selbsteinschätzung des Modells. Prüfe besonders selbstsicher vorgetragene Fehlurteile. |

### So wählst du ein Modell aus

Teste zunächst mit wenigen Meldungen, ob beide Modelle zuverlässig gültiges JSON liefern. Verwende anschließend beispielsweise 30–50 selbst bewertete, bisher ungesehene Meldungen, darunter widersprüchliche, irrelevante und mehrdeutige Fälle. Nutze dieselbe Sprache, die später im Feed vorkommt. Tausche die Reihenfolge der Modelle für einen zweiten Zeitvergleich. Achte auf wiederholte Fehler, unbelegte Behauptungen und schwankende Urteile. Drei Wiederholungen desselben Artikels bleiben ein einziger unabhängiger Testfall. Die fünf mitgelieferten Beispiele sind synthetisch und reichen für eine belastbare Modellwahl nicht aus.

Der Vergleich verwendet ein festes simuliertes Binance-Szenario vom 1. Januar 2025. Ergebnisse sind Forschungsdaten. Aussagen über Trading-Gewinne oder die tatsächliche Kurswirkung lassen sich daraus nicht ableiten.

## 6. Optional einen Cloud-Anbieter vergleichen

Ein Cloud-Modell erhält Titel, Zusammenfassung und Marktkontext. Verwende nur freigegebene, unkritische Texte. Hinterlege den passenden Schlüssel privat in der lokalen `.env` oder als Umgebungsvariable. Beispiele stehen in `.env.example`. Gib Schlüssel nie als Modellnamen ein und übernimm sie nicht in Git. Für die Codex-Cloud muss der Anbieter zusätzlich über das Netzwerk erreichbar sein.

| Anbieter | Beispiel für `-m` | Umgebungsvariable |
| --- | --- | --- |
| OpenAI | `gpt-4o-mini` | `OPENAI_API_KEY` |
| Anthropic | `anthropic/claude-sonnet-4-20250514` | `ANTHROPIC_API_KEY` |
| Google | `gemini/gemini-2.5-flash` | `GEMINI_API_KEY` |

Prüfe, welche Modellnamen dein Anbieter aktuell für deinen Zugang unterstützt. Ein möglicher Vergleich nach Einrichtung von OpenAI und Ollama ist folgender.

```bash
autohedge compare -m ollama_chat/qwen2.5:3b -m gpt-4o-mini --format html > lokal-cloud.html
autohedge --usage
```

Cloud-Aufrufe können Kosten verursachen. Die Zahl der geplanten Klassifizierungen entspricht der Modellanzahl mal der Zahl der Durchläufe mal der Zahl der Pakete pro Durchlauf (Fallzahl durch fünf teilen und aufrunden). Setze vorab die gewünschten Grenzen in `.env`, zum Beispiel `AUTOHEDGE_DAILY_USD=0` für einen Test ohne freigegebenes API-Budget. Ohne gesetzte Grenzen ist der Modellverbrauch unbegrenzt. Der Kostenprüfer reserviert vor jedem Aufruf vorsichtig bis zum maximalen Kontext. Prüfe die tatsächliche Abrechnung beim Anbieter.

## 7. Fehler verstehen und das ausgewählte Modell übernehmen

- `provider_error` kann auf ein fehlendes Modell, einen nicht erreichbaren Server oder einen ungültigen Schlüssel hinweisen. Prüfe bei Ollama zuerst `ollama list` und `OLLAMA_API_BASE`.
- `budget_blocked` bedeutet, dass die Reservierung das verfügbare Budget übersteigt oder verlässliche Preisdaten fehlen. Bei einem Budget- oder Anbieterfehler stoppt der Vergleich für diesen Kandidaten. Weitere Kandidaten werden separat geprüft.
- `invalid_response` bedeutet, dass das Modell das erwartete Format oder die Zuordnung der Artikel verfehlt hat. `insufficient_evidence` bedeutet, dass es die gesamte Gruppe mangels Belegen nicht bewertet hat.
- Bei unvollständigen Ergebnissen liefert die CLI Exitcode 1 und gibt trotzdem den Bericht aus. Exitcode 2 weist auf Eingabefehler hin.

Um einen Kandidaten dauerhaft für die Nachrichtenklassifizierung auszuwählen, setze zum Beispiel `AUTOHEDGE_MODEL_SENTIMENT=ollama_chat/qwen2.5:3b` in deiner privaten `.env`. Ein Vergleich ändert diese Einstellung nicht. Bei einer Marktprüfung mit `--classify-news` wird das konfigurierte Modell nur bei einer Warnung mit passenden Meldungen aufgerufen.
