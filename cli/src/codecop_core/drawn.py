"""One screen before and after, drawn as SVG text for the pull request: both sides cropped to the marked element with
some room, enlarged, the element outlined, a BEFORE / AFTER label and the mark's words above each. The screenshots are
embedded as data addresses; GitHub serves the file from the side reference as it is."""
import base64
import html
import textwrap

WIDTH, GAP, STRIP = 880, 16, 40  # STRIP: the label and up to two lines of the mark's words


def _near(a, b, room=60):
    return not (a[0] + a[2] + room < b[0] or b[0] + b[2] + room < a[0] or a[1] + a[3] + room < b[1] or b[1] + b[3] + room < a[1])


def pair(before, after):
    """before, after: (png bytes, width, height, marks [(box, says)], shows). The SVG text and its height, or None when
    neither side has a mark or the words above a side do not fit in two lines (the plain pictures then). The crop: around the after side's first mark when the before side marked the same place,
    else the before side's first mark (the after layout may have moved), else the after side's; and the marks near it."""
    sides = [("BEFORE", "#cf222e", *before), ("AFTER", "#1a7f37", *after)]
    was, now = before[3], after[3]
    first = next((box for box, _ in now[:1] if any(_near(old, box) for old, _ in was)), None) or (was or now or [(None,)])[0][0]
    if first is None:
        return None
    boxes = [box for *_, marks, _ in sides for box, _ in marks if _near(box, first)]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    w_all, h_all = min(s[3] for s in sides), min(s[4] for s in sides)
    cw, ch = min(max(x1 - x0 + 80, 480), w_all), min(max(y1 - y0 + 48, 90), h_all)
    cx, cy = min(max(0, (x0 + x1 - cw) / 2), w_all - cw), min(max(0, (y0 + y1 - ch) / 2), h_all - ch)
    pw = (WIDTH - GAP) / 2
    stacked = ch * min(pw / cw, 2, 320 / ch) < 56  # a strip too thin side by side goes one above the other
    pw = WIDTH if stacked else pw
    scale = min(pw / cw, 2, 320 / ch)
    vw, vh = cw * scale, ch * scale
    height = round(2 * (STRIP + vh) + GAP if stacked else STRIP + vh)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" viewBox="0 0 {WIDTH} {height}" '
           'font-family="-apple-system,Segoe UI,Helvetica,Arial,sans-serif">', f'<rect width="{WIDTH}" height="{height}" fill="#fff"/>']
    for i, (label, colour, data, w, h, marks, shows) in enumerate(sides):
        ox = (WIDTH - vw) / 2 if stacked else i * (pw + GAP) + (pw - vw) / 2
        oy = i * (STRIP + vh + GAP) if stacked else 0
        inside = [(box, says) for box, says in marks if _near(box, (cx, cy, cw, ch), 0)]
        words = " ".join(((inside[0][1] if inside else "") or shows or "").split())
        if len(lines := textwrap.wrap(words, max(int((vw - 70) / 6.6), 10))) > 2:
            return None
        out.append(f'<rect x="{ox:.1f}" y="{oy:.1f}" width="62" height="18" rx="9" fill="{colour}"/>'
                   f'<text x="{ox + 31:.1f}" y="{oy + 13:.1f}" font-size="11" font-weight="700" fill="#fff" text-anchor="middle">{label}</text>'
                   + "".join(f'<text x="{ox + 70:.1f}" y="{oy + 13.5 + 15 * j:.1f}" font-size="12" fill="#1f2328">{html.escape(line)}</text>'
                             for j, line in enumerate(lines)))
        image = base64.b64encode(data).decode()
        out.append(f'<svg x="{ox:.1f}" y="{oy + STRIP:.1f}" width="{vw:.1f}" height="{vh:.1f}" viewBox="{cx:.0f} {cy:.0f} {cw:.0f} {ch:.0f}">'
                   f'<image width="{w}" height="{h}" href="data:image/png;base64,{image}"/>'
                   + "".join(f'<rect x="{x - 5}" y="{y - 5}" width="{bw + 10}" height="{bh + 10}" rx="6" fill="none" stroke="{colour}" '
                             f'stroke-width="{3 / scale:.2f}" stroke-dasharray="{8 / scale:.1f} {4 / scale:.1f}"/>' for (x, y, bw, bh), _ in inside)
                   + f'</svg><rect x="{ox:.1f}" y="{oy + STRIP:.1f}" width="{vw:.1f}" height="{vh:.1f}" rx="4" fill="none" stroke="#d0d7de"/>')
    return "".join(out) + "</svg>", height
