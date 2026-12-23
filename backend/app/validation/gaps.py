"""What the gates do NOT check, because the stored data cannot show it. Recorded with every
completed run, so that "passed" is never read as covering these."""
from __future__ import annotations

KNOWN_GAPS = (
    "undercuts: cad-mcp lists only the O-ring grooves it cut itself; finding others needs an "
    "analysis of the faces against the mould pull direction",
    "self-intersections: the stored validity flag is OpenCascade's standard B-rep check, not a "
    "full self-intersection test",
    "walls outside the handle shell, e.g. around the brush-head socket",
    "draft outside the handle cone: neck, boss, end cap and brush head",
    "O-ring stretch, inner diameter and material",
    "real IPX7 protection: needs a physical immersion test",
)
