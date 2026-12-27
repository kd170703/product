"""Rebuild the bundled webfont from the unmodified Golos Text 2.005 TTF.

Optional maintainer command: install Brotli alongside fonttools, then run
python scripts/build_webfont.py. The application needs only the finished WOFF2.
Both fonts are distributed under SIL OFL 1.1 (see static/monitoring/fonts/OFL.txt).
"""

from pathlib import Path

from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

DIRECTORY = Path(__file__).resolve().parents[1] / "static" / "monitoring" / "fonts"
DIGITS = "zero one two three four five six seven eight nine".split()


def build():
    with TTFont(DIRECTORY / "GolosText.ttf", recalcTimestamp=False) as font:
        # Keep the original copyright, license, author and trademark records.
        for record in font["name"].names:
            if record.nameID in (1, 3, 4, 6, 25) or record.nameID >= 256:
                text = record.toUnicode().replace("Golos Text", "FinCulture Text")
                record.string = text.replace("GolosText", "FinCultureText").encode(
                    record.getEncoding()
                )

        # Some .tf glyphs in this upstream version still use proportional widths.
        # Align the default metrics and both variable advance representations
        # (HVAR and gvar phantom points) with zero.tf, preserving the outlines.
        widths = font["HVAR"].table.AdvWidthMap.mapping
        variations = font["gvar"].variations
        metrics = font["hmtx"]
        width = metrics["zero.tf"][0]
        for digit in DIGITS:
            name = digit + ".tf"
            old, bearing = metrics[name]
            shift = round((width - old) / 2)
            if shift:
                glyph = font["glyf"][name]
                if not glyph.isComposite() or len(glyph.components) != 1:
                    raise ValueError(f"Unexpected outline in {name}")
                glyph.components[0].x += shift
                metrics[name] = (width, bearing + shift)
            widths[name] = widths["zero.tf"]
            for var, reference in zip(variations[name], variations["zero.tf"], strict=True):
                if var.axes != reference.axes:
                    raise ValueError(f"Unexpected variation axes in {name}")
                var.coordinates[-3] = reference.coordinates[-3]

        for weight in (400, 500, 600, 650, 700, 900):
            instance = instantiateVariableFont(font, {"wght": weight})
            advances = {instance["hmtx"][digit + ".tf"][0] for digit in DIGITS}
            if len(advances) != 1:
                raise ValueError(f"Unequal digit widths at weight {weight}")
        font.flavor = "woff2"
        font.save(DIRECTORY / "FinCultureText.woff2")


if __name__ == "__main__":
    build()
