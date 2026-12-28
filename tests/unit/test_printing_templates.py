"""Template resources: the files the renderer needs are shipped and readable."""

from __future__ import annotations

import re
import tomllib
from importlib import resources
from pathlib import Path

import pytest

from pharmadesk.printing import html as receipt_html

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = resources.files("pharmadesk.printing").joinpath("templates")

EXPECTED_TEMPLATES = {
    "measure.js",
    "receipt.css",
    "receipt.html",
    "receipt_banner.html",
    "receipt_item_row.html",
    "receipt_meta_row.html",
    "receipt_note.html",
    "receipt_total_row.html",
}

RECEIPT_TOKENS = {
    "BANNERS",
    "DISCOUNT_CLASS",
    "FOOTER",
    "ITEM_ROWS",
    "LEGAL_LINE",
    "META_ROWS",
    "NOTES",
    "PAPER_KIND",
    "PAPER_MODE",
    "PHARMACY_ADDRESS",
    "PHARMACY_NAME",
    "PHARMACY_PHONE",
    "STYLES",
    "TITLE",
    "TOTAL_ROWS",
}

_CSS_TOKENS = {"CONTENT_WIDTH_MM", "CONTENT_PADDING_MM"}
_TOKEN = re.compile(r"\{\{([A-Z0-9_]+)\}\}")


def test_package_ships_exactly_the_expected_templates() -> None:
    shipped = {entry.name for entry in TEMPLATES.iterdir() if entry.is_file()}
    assert shipped == EXPECTED_TEMPLATES


@pytest.mark.parametrize("name", sorted(EXPECTED_TEMPLATES))
def test_template_is_readable_and_non_empty(name: str) -> None:
    text = receipt_html._template(name)
    assert text.strip()
    assert "\ufffd" not in text


def test_receipt_template_declares_the_renderer_tokens() -> None:
    tokens = set(_TOKEN.findall(receipt_html._template("receipt.html")))
    assert tokens == RECEIPT_TOKENS


def test_styles_template_exposes_only_the_layout_tokens() -> None:
    tokens = set(_TOKEN.findall(receipt_html._template("receipt.css")))
    assert tokens == _CSS_TOKENS


def test_measure_script_publishes_state_and_measures_the_receipt_only() -> None:
    script = receipt_html.read_measure_script()
    assert "__pharmadeskMeasureState" in script
    assert 'getElementById("receipt")' in script
    assert "document.documentElement" not in script
    for financial in ("amount", "price", "discount", "paid", "change"):
        assert financial not in script.lower()


def test_wheel_target_includes_the_whole_printing_package() -> None:
    config = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = config["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert "src/pharmadesk" in wheel["packages"]
    assert not wheel.get("exclude")
    assert not wheel.get("only-include")
    package_dir = PROJECT_ROOT / wheel["packages"][0]
    assert (package_dir / "printing" / "templates" / "receipt.html").is_file()
