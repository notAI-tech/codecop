"""PR illustrations. Embed the original screenshot and draw over it without changing the proof."""
import base64
import html
import textwrap

WIDTH, GAP, STRIP = 880, 16, 40  # STRIP: the label and up to two lines of the mark's words


def single(data, mime, w, h, boxes):
    """Frame all marks, including distant ones. Captions wrap in the PR, outside the image."""
    def crop(axis, size, minimum):
        start = min(b[axis] for b in boxes)
        end = max(b[axis] + b[axis + 2] for b in boxes)
        span = min(size, max(minimum, end - start + 96))
        return max(0, min(size - span, (start + end - span) / 2)), span

    left, width = crop(0, w, 520)
    top, height = crop(1, h, 160)
    scale = min(1.5, (WIDTH - 32) / width, 760 / height)
    vw, vh = round(width * scale) + 32, round(height * scale) + 32
    image = base64.b64encode(data).decode()
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{vw}" height="{vh}" viewBox="0 0 {vw} {vh}">',
           f'<svg x="16" y="16" width="{width * scale}" height="{height * scale}" viewBox="{left} {top} {width} {height}">'
           f'<image width="{w}" height="{h}" href="data:{mime};base64,{image}"/></svg>']
    labels, badges = [], []

    def free(u, v):
        return all(abs(u - a) >= 24 or abs(v - b) >= 24 for a, b in badges)

    for n, (x, y, bw, bh) in enumerate(boxes, 1):
        x, y = 12 + (x - left) * scale, 12 + (y - top) * scale
        rect = f'<rect x="{x}" y="{y}" width="{bw * scale + 8}" height="{bh * scale + 8}" rx="6" fill="none"'
        out.extend([rect + ' stroke="white" stroke-width="5"/>', rect + ' stroke="#0969da" stroke-width="3"/>'])
        if len(boxes) > 1:
            corners = [(x, y), (x + bw * scale + 8, y), (x, y + bh * scale + 8),
                       (x + bw * scale + 8, y + bh * scale + 8)]
            for u, v in corners:
                if free(u, v):
                    x, y = u, v
                    break
            else:
                # Tiny or overlapping controls: move the badge and draw a leader back to the box.
                points = ((u, v) for v in range(12, vh - 11, 24) for u in range(12, vw - 11, 24) if free(u, v))
                u, v = min(points, key=lambda p: (p[0] - x)**2 + (p[1] - y)**2, default=(x, y))
                out.append(f'<path d="M{x} {y} L{u} {v}" stroke="#0969da" stroke-width="2"/>')
                x, y = u, v
            badges.append((x, y))
            labels.append(f'<circle cx="{x}" cy="{y}" r="11" fill="#0969da" stroke="white" stroke-width="2"/>'
                          f'<text x="{x}" y="{y + 4}" fill="white" font-family="sans-serif" font-weight="bold" '
                          f'font-size="12" text-anchor="middle">{n}</text>')
    return "".join(out + labels) + "</svg>", vw


def pair(before, after):
    """Use a common crop for a simple comparison. Otherwise let each side frame its own marks."""
    sides = [("BEFORE", "#cf222e", *before), ("AFTER", "#1a7f37", *after)]
    boxes = [box for *_, marks, _ in sides for box, _ in marks]
    if not boxes:
        return None
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    w_all, h_all = min(s[3] for s in sides), min(s[4] for s in sides)
    if x1 > w_all or y1 > h_all:
        return None  # a shared crop would hide a mark on the larger screenshot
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
        words = " ".join(((marks[0][1] if marks else "") or shows or "").split())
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
                             f'stroke-width="{3 / scale:.2f}" stroke-dasharray="{8 / scale:.1f} {4 / scale:.1f}"/>' for (x, y, bw, bh), _ in marks)
                   + f'</svg><rect x="{ox:.1f}" y="{oy + STRIP:.1f}" width="{vw:.1f}" height="{vh:.1f}" rx="4" fill="none" stroke="#d0d7de"/>')
    return "".join(out) + "</svg>", height
