import base64
import json
import os
from pathlib import Path

from verify import comparisons

rows = comparisons()


def file(n):
    return Path(n).read_text()


fonts = Path(os.environ["NOTE_FONTS"])
css = ""
for family, name, weights in [
    ("archivo", "Body", [400, 600, 700]),
    ("source-serif-4", "Book", [500]),
    ("ibm-plex-mono", "Mono", [500]),
]:
    css += "/* " + (fonts / family / "LICENSE").read_text().replace("*/", "* /") + " */\n"
    for w in weights:
        encoded = base64.b64encode(
            (fonts / family / "files" / f"{family}-latin-{w}-normal.woff2").read_bytes()
        ).decode()
        css += f"@font-face{{font-family:{name};font-weight:{w};"
        css += f"src:url(data:font/woff2;base64,{encoded})}}"
data = json.dumps(rows, separators=(",", ":"))
style = css + file("skin.css")
for variant in ["paper", "card"]:
    out = file(variant + ".tpl").replace("@@STYLE@@", style).replace("@@DATA@@", data)
    Path("onoda-note.html" if variant == "paper" else "card.html").write_text(out)
