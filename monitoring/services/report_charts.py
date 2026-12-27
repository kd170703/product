"""Self-contained plots for Word. Render only programmatically built SVG.

All source strings enter XML as text. No external images, links, input markup
or system fonts are used. The complete observations stay in the editable table.
"""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

from .presentation import grouped_number

FONT = Path(__file__).resolve().parents[2] / "static" / "monitoring" / "fonts" / "GolosText.ttf"
WIDTH = 1100
INK = "#162c46"
MUTED = "#415b73"
PALETTE = ("#1e59ae", "#007667", "#a24a00", "#7643a2", "#ac305a", "#526321", "#006f8e")


@lru_cache(maxsize=1)
def _advances():
    from fontTools.ttLib import TTFont

    with TTFont(FONT) as font:
        em = font["head"].unitsPerEm
        metrics = font["hmtx"]
        return {chr(key): metrics[name][0] / em for key, name in font.getBestCmap().items()}


def _width(text, size):
    advances = _advances()
    return sum(advances.get(ch, 1) for ch in str(text)) * size


def _lines(value, width, size, maximum=3):
    """Wrap to measured Cyrillic glyph widths, including unbroken tokens."""
    lines = []
    remaining = " ".join(str(value).split())
    while remaining and len(lines) < maximum:
        used = 0
        for position, char in enumerate(remaining):
            used += _width(char, size)
            if used > width:
                break
        else:
            lines.append(remaining)
            remaining = ""
            break
        if len(lines) == maximum - 1:
            lines.append(remaining[: max(1, position - 2)].rstrip() + "…")
            break
        split = remaining.rfind(" ", 0, position + 1)
        if split < 1:
            split = max(1, position)
        lines.append(remaining[:split])
        remaining = remaining[split:].lstrip()
    return lines


def _element(parent, tag, **attrs):
    return ET.SubElement(parent, tag, {k.replace("_", "-"): str(v) for k, v in attrs.items()})


def _label(parent, x, y, value, size=17, *, anchor="start", color=INK, bold=False, limit=None):
    if limit:
        size = min(size, size * limit / max(1, _width(value, size)))
    node = _element(
        parent,
        "text",
        x=x,
        y=y,
        font_size=round(size, 2),
        fill=color,
        text_anchor=anchor,
        font_weight=700 if bold else 400,
    )
    node.text = str(value)


def _number(value):
    # Short axis labels only. The table retains each source decimal.
    if value == 0:
        return "0"
    if abs(value) >= 1e10 or abs(value) < 0.0001:
        return f"{value:.4g}".replace(".", ",")
    return f"{value:,.7f}".rstrip("0").rstrip(".").replace(",", "\u202f").replace(".", ",")


def _single(svg, spec, number):
    row = spec["rows"][0]
    number = grouped_number(number)
    unit = str(spec["unit"])
    title = spec["title"] + (" — " + str(spec["labels"][0]) if row.get("answer") else "")
    context = " · ".join(filter(None, (spec["period"], spec["territory"], spec["group"])))
    titles = _lines(title, 780, 23)
    notes = _lines(context, 787, 17) + _lines("Источник: " + spec["source_name"], 787, 17)
    units = [] if unit == "%" else _lines(unit, 215, 18)
    height = 24 + max(len(titles) * 29 + len(notes) * 23, 50 + len(units) * 23)
    _element(svg, "line", x1=258, x2=258, y1=9, y2=height - 9, stroke="#afc7d9", stroke_width=2)
    _label(
        svg,
        12,
        53,
        number + ("%" if unit == "%" else ""),
        43,
        color="#125e85",
        bold=True,
        limit=222,
    )
    for i, line in enumerate(units):
        _label(svg, 12, 78 + i * 23, line, 18, color=MUTED)
    for i, line in enumerate(titles):
        _label(svg, 288, 31 + i * 29, line, 22, bold=True)
    for i, line in enumerate(notes):
        _label(svg, 288, 29 + len(titles) * 29 + i * 23, line, 17, color=MUTED)
    return height


def _axis(values, *, line=False):
    lo = min(0, min(values))
    hi = max(0, max(values))
    # A zoomed line needs room for its labels. Bars always start at zero.
    if line and 0 < min(values) < hi and min(values) >= hi * 0.75:
        pad = max((hi - min(values)) / 6, hi * 0.01)
        lo = min(values) - pad
        hi += pad
    if hi == lo:
        hi = 1
    raw = (hi - lo) / 5
    scale = 10 ** math.floor(math.log10(raw))
    step = next(m * scale for m in (1, 2, 2.5, 5, 10) if m * scale >= raw)
    return [i * step for i in range(math.floor(lo / step), math.ceil(hi / step) + 1)]


def _bars(svg, top, labels, values):
    """Use a common zero baseline even with both positive and negative values."""
    lo, hi = min(0, min(values)), max(0, max(values))
    sw = 518 / (hi - lo or 1)
    zero = 355 - lo * sw
    y = top + 8
    for label, value in zip(labels, values):
        description = _lines(label, 315, 17) or [""]
        row_height = max(45, len(description) * 22 + 16)
        middle = y + row_height / 2
        for i, line in enumerate(description):
            _label(svg, 16, middle + 6 + 22 * i - 11 * (len(description) - 1), line)
        _element(
            svg,
            "rect",
            x=min(zero, zero + value * sw),
            y=middle - 10,
            width=abs(value * sw),
            height=20,
            rx=4,
            fill=PALETTE[0],
        )
        _label(svg, WIDTH - 18, middle + 6, _number(value), 18, anchor="end", bold=True, limit=186)
        y += row_height
    _element(svg, "line", x1=zero, x2=zero, y1=top + 8, y2=y, stroke="#8aa7bb", stroke_width=2)
    return y + 10


def _plot(svg, top, spec):
    datasets = spec["datasets"]
    labels = [str(x) for x in spec["labels"]]
    values = [v for series in datasets for v in series["values"] if v is not None]
    if (
        spec["kind"] == "bar"
        and len(datasets) == 1
        and len(labels) <= 12
        and len(values) == len(labels)
    ):
        return _bars(svg, top, labels, values)
    line = spec["kind"] == "line"
    ticks = _axis(values, line=line)
    if ticks[0] > 0:
        _label(
            svg,
            16,
            top,
            "Показан диапазон значений. Шкала начинается с " + _number(ticks[0]) + ".",
            16,
            color=MUTED,
        )
        top += 20
    left = min(222, max(72, max(_width(_number(t), 16) for t in ticks) + 36))
    width = WIDTH - left - 72
    height = 293
    top += 31
    bottom = top + height

    def y(value):
        return bottom - (value - ticks[0]) / (ticks[-1] - ticks[0]) * height

    positions = spec.get("x_values") or list(range(len(labels)))
    span = positions[-1] - positions[0]
    step = width / len(labels)

    def x(i):
        if line and span:
            return left + (positions[i] - positions[0]) * width / span
        return left + (i + 0.5) * step

    for tick in ticks:
        _element(
            svg,
            "line",
            x1=left,
            x2=left + width,
            y1=y(tick),
            y2=y(tick),
            stroke="#cdddea" if tick else "#8aa7bb",
            stroke_width=1.5,
        )
        _label(
            svg,
            left - 14,
            y(tick) + 5,
            _number(tick),
            16,
            anchor="end",
            color=MUTED,
            limit=left - 20,
        )
    last = -1000
    for i, label in enumerate(labels):
        # Sparse ticks must respect actual date spacing, not just row count.
        if i not in (0, len(labels) - 1) and (x(i) - last < 158 or x(len(labels) - 1) - x(i) < 158):
            continue
        last = x(i)
        for j, part in enumerate(_lines(label, 144, 15, 2)):
            _label(svg, x(i), bottom + 27 + 19 * j, part, 15, anchor="middle", color=MUTED)
    for index, series in enumerate(datasets):
        color = PALETTE[index % len(PALETTE)]
        group = _element(svg, "g", fill=color)
        _element(group, "title").text = str(series["label"])
        points = series["values"]
        bar = step * 0.72 / len(datasets)
        prev = None
        for i, value in enumerate(points):
            if value is None:
                prev = None
                continue
            cx, cy = x(i), y(value)
            if line:
                if prev is not None:
                    _element(
                        group,
                        "line",
                        x1=prev[0],
                        y1=prev[1],
                        x2=cx,
                        y2=cy,
                        stroke=color,
                        stroke_width=3,
                    )
                prev = (cx, cy)
                _element(group, "circle", cx=cx, cy=cy, r=5 if len(labels) < 55 else 2.8)
            else:
                cx += bar * (index - (len(datasets) - 1) / 2)
                _element(
                    group,
                    "rect",
                    x=cx - bar * 0.45,
                    y=min(cy, y(0)),
                    width=bar * 0.9,
                    height=abs(y(0) - cy),
                )
            if (
                len(datasets) == 1
                and len(labels) <= 6
                and (
                    not line
                    or min(
                        cx - x(i - 1) if i else width,
                        x(i + 1) - cx if i + 1 < len(labels) else width,
                    )
                    >= 122
                )
            ):
                _label(
                    group,
                    cx,
                    cy - 13 if value >= 0 else cy + 19,
                    _number(value),
                    16,
                    anchor="middle",
                    color=color,
                    bold=True,
                    limit=112,
                )
    return bottom + 58


def fits_on_page(spec):
    """Keep distinct series identifiable and each category labelled in print."""
    return len(spec["datasets"]) <= len(PALETTE) and (
        spec["kind"] != "bar" or len(spec["labels"]) <= 12
    )


def chart_svg(spec, number):
    svg = ET.Element("svg", {"xmlns": "http://www.w3.org/2000/svg", "font-family": "Golos Text"})
    if len(spec["rows"]) == 1:
        height = _single(svg, spec, number)
    else:
        y = 33
        for text in _lines(spec["title"], WIDTH - 50, 25):
            _label(svg, 16, y, text, 24, bold=True)
            y += 32
        description = " · ".join(
            filter(None, (spec["unit"], spec["territory"], spec["group"], spec["period_summary"]))
        )
        for text in _lines(description, WIDTH - 40, 17):
            _label(svg, 16, y, text, 17, color=MUTED)
            y += 24
        if len(spec["datasets"]) > 1:
            for i, series in enumerate(spec["datasets"]):
                _element(svg, "circle", cx=25, cy=y - 5, r=6, fill=PALETTE[i % len(PALETTE)])
                for part in _lines(series["label"], WIDTH - 65, 17):
                    _label(svg, 43, y, part, 17)
                    y += 22
        y = _plot(svg, y, spec) + 14
        for text in _lines("Источник: " + spec["source_name"], WIDTH - 40, 16):
            _label(svg, 16, y, text, 16, color=MUTED)
            y += 22
        height = y + 3
    svg.set("width", str(WIDTH))
    svg.set("height", str(height))
    svg.set("viewBox", f"0 0 {WIDTH} {height}")
    return ET.tostring(svg, encoding="unicode")


def render_png(spec, number):
    import resvg_py

    return resvg_py.svg_to_bytes(
        svg_string=chart_svg(spec, number),
        background="#ffffff",
        skip_system_fonts=True,
        font_files=[str(FONT)],
        font_family="Golos Text",
        zoom=1.6,
    )
