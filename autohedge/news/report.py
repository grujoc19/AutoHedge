"""Standalone, script-free German comparison report. Treat model text as data."""

from html import escape

CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f4f6f7;color:#152e36;font:16px/1.5 system-ui,sans-serif}
main{width:min(1160px,93%);margin:38px auto 70px}
header{background:#12333d;color:white;padding:28px 32px;border-radius:16px}
h1{font-size:clamp(25px,4vw,36px);margin:8px 0;letter-spacing:-.03em}
header b,small{font-size:12px;letter-spacing:.08em;text-transform:uppercase}
header b{color:#8ce5c8} header p{margin:0;color:#d9e7ea}
aside{background:#fff1cf;color:#654513;border-left:4px solid #d39220;padding:14px 20px;margin-top:18px}
h2{font-size:21px;margin:30px 0 12px}
.scroll{overflow:auto}table{width:100%;border-collapse:collapse;background:white;font-variant-numeric:tabular-nums}
th,td{text-align:right;white-space:nowrap;padding:14px;border-bottom:1px solid #dce5e7}
th{font-size:13px;background:#dfe9eb}th:first-child,td:first-child{text-align:left;font-weight:650}
p{margin:6px 0 14px}small,.note{color:#526a74} .note{font-size:14px}
section{margin:16px 0;padding:22px;border:1px solid #d9e3e5;border-radius:12px;background:white;overflow-wrap:anywhere;break-inside:avoid}
h3{margin:4px 0 0;font-size:19px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,310px),1fr));gap:14px}
article{padding:16px;background:#f3f7f8;border-radius:8px;border-top:3px solid #8da6b1}
article.good{border-color:#168566}article.bad{border-color:#dc8619;background:#fff8ec}
article b{display:block;color:#193d4a}
article span{font-size:13px;font-weight:650;color:#31515b}article.bad span{color:#965000}
input{accent-color:#147d65}label{cursor:pointer;font-weight:600}
#diff:checked ~ section.same{display:none}
@media print{body{background:white}main{width:100%;margin:0}th,td{padding:5px;font-size:10px}header{color:#12333d;background:white}header p,header b{color:#12333d}}
"""


def _categories(item: dict) -> tuple:
    return (
        item["sentiment"],
        item["relevance"],
        tuple(sorted(item["assets"])),
    )


def _labels(item: dict) -> str:
    sentiment, relevance, assets = _categories(item)
    return escape(
        f"{sentiment} · {relevance} · {', '.join(assets) or '—'}"
    )


def render_html(data: dict) -> str:
    models = data["models"]
    cases = data["cases"]
    title = "Modellvergleich für Nachrichten"
    blocks = [
        '<!doctype html><html lang="de"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>AutoHedge · {title}</title><style>{CSS}</style><main>",
        f"<header><b>AutoHedge / {escape(data['symbol'])} / Volumenspitze</b><h1>{title}</h1>",
        f"<p>{len(models)} Modelle · {len(cases)} Meldungen · Durchläufe pro Modell {data['repeat']}</p></header>",
    ]
    if data["demo"]:
        blocks.append(
            "<aside><strong>Kostenlose Demo mit simulierten Antworten.</strong> In Fall 4 bewerten die Beispiele dieselbe Meldung unterschiedlich. Zeiten und Kosten wurden nicht gemessen.</aside>"
        )
    blocks.append(
        '<h2>Ergebnisse</h2><div class="scroll"><table><thead><tr><th>Modell</th><th>Gültig</th><th>Sentiment</th><th>Relevanz</th><th>Assets</th><th>Alle drei</th><th>Median</th><th>USD geschätzt</th></tr></thead><tbody>'
    )
    cards = [[] for _ in cases]
    signatures = [set() for _ in cases]
    for model in models:
        name = escape(model["model"])
        summary = model["summary"]
        total = summary["labeled"]
        fields = ["sentiment", "relevance", "assets", "exact"]
        scores = [
            f"{summary['correct'][key]}/{total}" if total else "—"
            for key in fields
        ]
        ms = summary["median_ms"]
        cells = [
            name,
            f"{summary['valid']}/{summary['planned']}",
            *scores,
            f"{ms:,.0f} ms".replace(",", " ")
            if ms is not None
            else "—",
            summary["estimated_usd"] or "—",
        ]
        blocks.append(
            "<tr>"
            + "".join(f"<td>{value}</td>" for value in cells)
            + "</tr>"
        )
        for run in model["runs"]:
            for item in run.get("items", []):
                i = int(item["source_id"]) - 1
                ref = cases[i]["expected"]
                match = ref and _categories(item) == _categories(ref)
                style = ("good" if match else "bad") if ref else ""
                signatures[i].add(_categories(item))
                if ref:
                    signatures[i].add(_categories(ref))
                cards[i].append(
                    f'<article class="{style}"><b>{name} · Lauf {run["trial"]}</b>'
                    f"<span>{_labels(item)}</span><p>{escape(item['potential_impact'])}</p>"
                    f"<small>Unsicherheit {item['uncertainty']:.0%}</small></article>"
                )
    blocks.append(
        '</tbody></table></div><p class="note">Gültig zählt auswertbare Antworten pro Meldung. Treffer beziehen sich auf alle geplanten Fälle mit Referenz. Median pro erfolgreicher Anfrage. Ein Strich bedeutet fehlende Messwerte oder fehlende Referenzen.</p>'
    )
    for model in models:
        for run in model["runs"]:
            if run["status"] != "ok":
                blocks.append(
                    f"<aside>{escape(model['model'])} · Lauf {run['trial']} · ab Fall {run['start']} · {escape(run['status'])}</aside>"
                )
    blocks.append(
        '<h2>Antworten im Vergleich</h2><p class="note">Reihenfolge der Angaben &nbsp; Sentiment · Relevanz · Assets. Die Wirkung ist eine Hypothese. Unsicherheit ist eine Selbsteinschätzung des Modells.</p>'
    )
    blocks.append(
        '<input type="checkbox" id="diff"> <label for="diff">Nur Abweichungen und fehlende Antworten</label>'
    )
    for i, case in enumerate(cases):
        complete = len(cards[i]) == len(models) * data["repeat"]
        style = (
            "same"
            if complete and len(signatures[i]) == 1
            else "different"
        )
        ref = (
            _labels(case["expected"])
            if case["expected"]
            else "Keine Referenz"
        )
        blocks.append(
            f'<section class="{style}"><small>Fall {i + 1:02d}</small><h3>{escape(case["title"])}</h3><p>{escape(case["summary"])}</p><p><strong>Referenz</strong> &nbsp;{ref}</p><div class="grid">'
        )
        blocks.extend(cards[i])
        if not complete:
            blocks.append(
                '<article class="bad">Mindestens eine Antwort fehlt. Details stehen in der Übersicht.</article>'
            )
        blocks.append("</div></section>")
    return "".join(blocks) + "</main></html>"
