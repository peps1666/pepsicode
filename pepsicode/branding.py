"""Geometry and palette traced from the supplied PepsiCode identity.

Shared by the terminal mark and the optional asset export script. No image
libraries are required at runtime. Each cell in ``PIXELS`` is one square pixel
from the ``01 TERMINAL`` mark.
"""

INK = "#0D1616"
INK_TEXT = "#111316"
LIME = "#C2F865"
PAPER = "#FFFFFF"

# Exact 16x16 pixel mark traced from the ``01 TERMINAL`` panel of
# ``assets/brand-reference.png``; ``_`` marks the blinking prompt underscore.
PIXELS = (
    "############    ",
    "##############  ",
    "####  ######### ",
    "###    #########",
    "####    ########",
    "#####    #######",
    "#####    #######",
    "####    ########",
    "###    #########",
    "####  ######### ",
    "##############  ",
    "############    ",
    "#####           ",
    "#####           ",
    "#####  ________ ",
    "#####  ________ ",
)


def terminal_mark() -> list[str]:
    """Terminal half-block mark: seven columns and three rows (matching wordmark height)."""
    pixels = (
        "#####  ",
        "## ####",
        "### ###",
        "## ### ",
        "##     ",
        "## ____",
    )
    grid = [[cell != " " for cell in row] for row in pixels]
    blocks = {(False, False): " ", (True, False): "▀", (False, True): "▄", (True, True): "█"}
    return ["".join(blocks[top, bottom] for top, bottom in zip(grid[y], grid[y + 1])) for y in range(0, len(grid), 2)]
