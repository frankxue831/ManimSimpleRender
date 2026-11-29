"""Reusable schematic card, fitted text, and connector helpers for Manim Scenes.

Pure geometry helpers run without Manim; Mobject builders import Manim lazily so
author scenes can opt in without pulling Manim into non-render processes.
"""

import math

DEFAULT_PALETTE = {
    "background": "#0B1426",
    "light": "#EDF4FC",
    "cyan": "#38CFE4",
    "amber": "#FFBF47",
    "card_fill": "#13283E",
}


def compute_fit_scale(text_width, text_height, max_width, max_height):
    """Return a scale factor <= 1 fitting (text_width, text_height) within bounds."""
    if max_width <= 0 or max_height <= 0:
        raise ValueError("max_width and max_height must be positive")
    width_ratio = max_width / max(float(text_width), 0.001)
    height_ratio = max_height / max(float(text_height), 0.001)
    return min(1.0, width_ratio, height_ratio)


def choose_edge_endpoints(start_anchors, end_anchors, *, min_gap=0.15):
    """Pick opposing edge anchors between two boxes, falling back to curved routing.

    *start_anchors* and *end_anchors* each map ``center``, ``left``, ``right``,
    ``top``, and ``bottom`` to 3D coordinate sequences ``(x, y, z)``. Returns
    ``(kind, start_point, end_point)`` where ``kind`` is ``"straight"`` or
    ``"curved"``.
    """
    sc = [float(v) for v in start_anchors["center"]]
    ec = [float(v) for v in end_anchors["center"]]
    dx = ec[0] - sc[0]
    dy = ec[1] - sc[1]
    distance = math.hypot(dx, dy)
    if distance > 0.001:
        candidates = []
        if abs(dx) > 0.001:
            if dx > 0:
                h_pair = (start_anchors["right"], end_anchors["left"])
                h_clearance = float(h_pair[1][0]) - float(h_pair[0][0])
            else:
                h_pair = (start_anchors["left"], end_anchors["right"])
                h_clearance = float(h_pair[0][0]) - float(h_pair[1][0])
            candidates.append(("horizontal", h_clearance, h_pair[0], h_pair[1]))
        if abs(dy) > 0.001:
            if dy > 0:
                v_pair = (start_anchors["top"], end_anchors["bottom"])
                v_clearance = float(v_pair[1][1]) - float(v_pair[0][1])
            else:
                v_pair = (start_anchors["bottom"], end_anchors["top"])
                v_clearance = float(v_pair[0][1]) - float(v_pair[1][1])
            candidates.append(("vertical", v_clearance, v_pair[0], v_pair[1]))
        if abs(dy) > abs(dx):
            candidates.reverse()
        for _, clearance, a, b in candidates:
            if clearance > min_gap:
                return "straight", a, b
    a = start_anchors["right"]
    b = end_anchors["top"]
    if sum((float(bv) - float(av)) ** 2 for av, bv in zip(a, b)) < 0.01:
        b = end_anchors["bottom"]
    return "curved", a, b


def fitted_text(
    text,
    *,
    font=None,
    font_size=27,
    max_width=2.8,
    max_height=0.58,
    color=DEFAULT_PALETTE["light"],
):
    """Create a Manim Text object scaled down (never up) to fit inside max bounds."""
    from manim import Text

    kwargs = {"font_size": font_size, "color": color}
    if font:
        kwargs["font"] = font
    result = Text(text, **kwargs)
    result.scale(compute_fit_scale(result.width, result.height, max_width, max_height))
    return result


def schematic_card(
    label,
    *,
    width=3.1,
    height=0.9,
    corner_radius=0.16,
    font=None,
    font_size=27,
    stroke_color=DEFAULT_PALETTE["cyan"],
    stroke_width=2,
    fill_color=DEFAULT_PALETTE["card_fill"],
    fill_opacity=1.0,
    text_color=DEFAULT_PALETTE["light"],
    position=None,
    box_z_index=1,
    label_z_index=2,
):
    """Build a rounded schematic card VGroup and return ``(group, box, text)``."""
    from manim import RoundedRectangle, VGroup

    box = RoundedRectangle(
        width=width,
        height=height,
        corner_radius=corner_radius,
        stroke_color=stroke_color,
        stroke_width=stroke_width,
        fill_color=fill_color,
        fill_opacity=fill_opacity,
    )
    text = fitted_text(
        label,
        font=font,
        font_size=font_size,
        max_width=max(width - 0.3, 0.2),
        max_height=max(height - 0.32, 0.2),
        color=text_color,
    )
    group = VGroup(box, text)
    if position is not None:
        group.move_to(position)
    group.set_z_index(box_z_index)
    box.set_z_index(box_z_index)
    text.set_z_index(label_z_index)
    return group, box, text


def connect_cards(
    start_box,
    end_box,
    *,
    color=DEFAULT_PALETTE["cyan"],
    stroke_width=2,
    buff=0.04,
    min_gap=0.15,
    z_index=0,
):
    """Connect two boxes with an Arrow or CurvedArrow between opposing edge centers."""
    from manim import Arrow, CurvedArrow, PI

    def _anchors(mobject):
        return {
            "center": mobject.get_center(),
            "left": mobject.get_left(),
            "right": mobject.get_right(),
            "top": mobject.get_top(),
            "bottom": mobject.get_bottom(),
        }

    kind, start_pt, end_pt = choose_edge_endpoints(
        _anchors(start_box), _anchors(end_box), min_gap=min_gap
    )
    if kind == "straight":
        arrow = Arrow(start_pt, end_pt, buff=buff, color=color, stroke_width=stroke_width)
    else:
        arrow = CurvedArrow(start_pt, end_pt, angle=PI, color=color, stroke_width=stroke_width)
    arrow.set_z_index(z_index)
    return arrow
