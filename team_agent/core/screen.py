"""Screenshot-only geometry. No DOM access or action dispatch."""

# Included verbatim in the isolated reader. The task image has no PIL or numpy.
GEOMETRY_SCRIPT = r'''
def screen_geometry(rgb, width, height):
    import re
    if not (0 < width <= 2560 and 0 < height <= 1600 and len(rgb) == width * height * 3):
        return {}
    stride = width * 3
    links, edges, fills = [], {}, {}
    # Horizontal runs of equal RGB pixels reveal underlines, panel edges, and filled buttons.
    runs = re.compile(rb'([\x00-\xdf][\x00-\xff][\x00-\xff]|[\xe0-\xff][\x00-\xcf][\x00-\xcf])\1{13,}')
    y_max_ui = height - 35 if height >= 700 else height - 2
    for y in range(height):
        row = rgb[y*stride:(y+1)*stride]
        for match in runs.finditer(row):
            lo, hi = match.span()
            if lo % 3:
                continue
            x, span = lo // 3, (hi - lo) // 3
            color = match[1]
            r, g, b = color
            if 7 < y < height-4 and span <= 380 and b > max(r, g) + 35 and b > 130 and min(r, g) < 105:
                # Avoid classifying filled buttons or blue banners as links.
                if len(links) < 24 and all(
                    rgb[i+lo:i+hi].count(color) < span * 0.55
                    for i in ((y-1)*stride, (y+1)*stride)
                ):
                    links.append((x + span//2, y-6))
            if 30 <= span < width * 0.95 and min(color) <= 215 and (max(color) <= 226 or (min(color) <= 180 and max(color) - min(color) >= 35)):
                key = (x, span, color)
                if key in edges or len(edges) < 2048:
                    ys = edges.setdefault(key, [])
                    if len(ys) < 7:
                        ys.append(y)
            if 36 <= span <= 220 and 80 <= y < y_max_ui and (max(color) - min(color)) >= 30:
                fk = (x, span, color)
                if fk in fills:
                    lo_y, hi_y, cnt_y = fills[fk]
                    if y <= hi_y + 24 and (y - lo_y) <= 48:
                        fills[fk] = (lo_y, y, cnt_y + 1)
                elif len(fills) < 512:
                    fills[fk] = (y, y, 1)
    boxes, panel = [], None
    for (x, span, color), ys in edges.items():
        top, bottom = ys[0], ys[-1]
        size = bottom - top
        # Ignore repeated cell boundaries, taskbar widgets (y>=height-35), and incomplete boxes.
        if (2 <= len(ys) <= 4 and 16 <= size <= 130 and bottom < y_max_ui
                and all(min(y - top, bottom - y) <= 2 for y in ys)):
            cx_b, cy_b = x + span // 2, top + size // 2
            c_off = cy_b * stride + cx_b * 3
            center_white = min(rgb[c_off], rgb[c_off + 1], rgb[c_off + 2]) >= 220
            if (len(ys) == 2 and max(color) - min(color) <= 24 and min(color) >= 45) or (
                    center_white and 60 <= span <= 600 and 20 <= size <= 90 and top >= 80):
                if not any(abs(cx_b - bx) <= 6 and abs(cy_b - by) <= 6 for bx, by, _, _ in boxes):
                    boxes.append((cx_b, cy_b, span, size))
        if (span >= width * 0.36 and size >= height * 0.15 and 2 <= len(ys) <= 6
                and all(min(y-top, bottom-y) <= 2 for y in ys)
                and (panel is None or span*(size+1) > panel[2]*panel[3])):
            panel = (x, top, span, size+1)
    filled_buttons = []
    for (x, span, color), (lo_y, hi_y, cnt_y) in fills.items():
        bh = hi_y - lo_y + 1
        if 18 <= bh <= 48 and cnt_y >= 4:
            cy = lo_y + bh // 2
            mid_off = cy * stride
            lp = rgb[mid_off + (x + 2) * 3:mid_off + (x + 3) * 3]
            rp = rgb[mid_off + (x + span - 3) * 3:mid_off + (x + span - 2) * 3]
            if cnt_y >= bh * 0.6 or (lp == color and rp == color):
                cx = x + span // 2
                if not any(abs(cx - fx) <= 12 and abs(cy - fy) <= 12 for fx, fy in filled_buttons):
                    filled_buttons.append((cx, cy))
                if not any(abs(cx - bx) <= 12 and abs(cy - by) <= 12 for bx, by, _, _ in boxes):
                    boxes.append((cx, cy, span, bh))
    out = {"links": links, "boxes": sorted(boxes, key=lambda a: (a[1], a[0]))[:12], "panel": panel}
    if filled_buttons:
        out["buttons"] = sorted(filled_buttons, key=lambda a: (a[1], a[0]))[:12]
    return out
'''


def geometry_hint(value, width, height):
    """Accept only bounded center coordinates, never text or ambiguous w/h tuples."""
    if not isinstance(value, dict):
        return ""
    parts = []
    rows = value.get("links")
    if isinstance(rows, list):
        coords = [f"({row[0]}, {row[1]})" for row in rows[:24]
                  if isinstance(row, list) and len(row) == 2
                  and all(type(n) is int and 0 <= n < bound for n, bound in zip(row, (width, height)))]
        if coords:
            parts.append("Possible underlined links (center x,y) " + " ".join(coords))
    inputs, textareas, buttons = [], [], []
    btn_coords = []
    raw_btns = value.get("buttons")
    if isinstance(raw_btns, list):
        for row in raw_btns[:12]:
            if (isinstance(row, (list, tuple)) and len(row) == 2
                    and all(type(n) is int and 0 <= n < bound for n, bound in zip(row, (width, height)))):
                btn_coords.append((row[0], row[1]))
                buttons.append(f"({row[0]}, {row[1]})")
    boxes = value.get("boxes")
    if isinstance(boxes, list):
        for row in boxes[:12]:
            if (isinstance(row, (list, tuple)) and len(row) == 4
                    and all(type(n) is int and 0 <= n < bound
                            for n, bound in zip(row, (width, height, width, height)))):
                cx, cy, bw, bh = row
                if any(abs(cx - bx) <= 12 and abs(cy - by) <= 12 for bx, by in btn_coords):
                    continue
                pt = f"({cx}, {cy})"
                if bw >= 80 and bh >= 29:
                    textareas.append(pt)
                elif bw >= 60 and bh < 29:
                    inputs.append(pt)
                elif 16 <= bh <= 36:
                    buttons.append(pt)
    if inputs:
        parts.append("Possible input centers (x,y) " + " ".join(inputs))
    if textareas:
        parts.append("Possible textarea centers (x,y) " + " ".join(textareas))
    if buttons:
        parts.append("Possible button centers (x,y - click only, NEVER type into) " + " ".join(buttons))
    if not parts:
        return ""
    return "\nCurrent screen only (exact center pixels, do NOT add w/2). Match each candidate to its visible label before acting. " + ". ".join(parts)
