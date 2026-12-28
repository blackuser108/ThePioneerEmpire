"""Screenshot-only geometry. No DOM access or action dispatch."""

# Included verbatim in the isolated reader. The task image has no PIL or numpy.
GEOMETRY_SCRIPT = r'''
def screen_geometry(rgb, width, height):
    import re
    if not (0 < width <= 2560 and 0 < height <= 1600 and len(rgb) == width * height * 3):
        return {}
    stride = width * 3
    links, edges = [], {}
    # Horizontal runs of equal RGB pixels reveal underlines and panel edges.
    runs = re.compile(rb'([\x00-\xdf][\x00-\xdf][\x00-\xff])\1{13,}')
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
            if 30 <= span < width * 0.95 and max(color) <= 215 and min(color) <= 165:
                key = (x, span, color)
                if key in edges or len(edges) < 2048:
                    ys = edges.setdefault(key, [])
                    if len(ys) < 7:
                        ys.append(y)
    boxes, panel = [], None
    for (x, span, color), ys in edges.items():
        top, bottom = ys[0], ys[-1]
        size = bottom - top
        # Ignore repeated cell boundaries and incomplete boxes.
        if (len(ys) == 2 and 16 <= size <= 130 and bottom < height-2
                and max(color)-min(color) <= 24 and min(color) >= 45):
            boxes.append((x+span//2, top+size//2, span, size))
        if (span >= width * 0.36 and size >= height * 0.15 and 2 <= len(ys) <= 6
                and all(min(y-top, bottom-y) <= 2 for y in ys)
                and (panel is None or span*(size+1) > panel[2]*panel[3])):
            panel = (x, top, span, size+1)
    return {"links": links, "boxes": sorted(boxes, key=lambda a: (a[1], a[0]))[:12], "panel": panel}
'''


def geometry_hint(value, width, height):
    """Accept only bounded coordinates, never text from the environment."""
    if not isinstance(value, dict):
        return ""
    parts = []
    for key, label, count, limit in (
        ("links", "Possible underlined links (center x,y)", 2, 24),
        ("boxes", "Possible boxes (center x,y,width,height)", 4, 12),
    ):
        rows = value.get(key)
        if not isinstance(rows, list):
            continue
        coords = [str(tuple(row)) for row in rows[:limit]
                  if isinstance(row, list) and len(row) == count
                  and all(type(n) is int and 0 <= n < bound
                          for n, bound in zip(row, (width, height, width, height)))]
        if coords:
            parts.append(label + " " + " ".join(coords))
    if not parts:
        return ""
    return "\nCurrent screen only. Match each candidate to its visible label before acting. " + ". ".join(parts)
