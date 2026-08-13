"""Every CRUMB this package emits must carry the current wire version.

CrumbContext hand-wrote ``BEGIN CRUMB\\nv=1.3`` as a string literal in two
places and kept emitting 1.3 long after the spec moved to 1.4. Nothing caught
it, because nothing compared the literal against the spec — there was no shared
parser to compare against.

These tests bind the emitters to ``crumb_core.WIRE_VERSION``, so the version can
only move by moving the spec.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from crumb_core import WIRE_VERSION, parse_crumb

from crumbcontext.anchors import anchors_to_crumb, extract_anchors
from crumbcontext.demo import counterfactual_payload
from crumbcontext.bundle import route_to_directory
from crumbcontext.counterfactual import CounterfactualSpec
from crumbcontext.models import ContextBlock
from crumbcontext.router import RouterConfig

SAMPLE = (
    "Deploy from /srv/app/main.py after checking https://example.com/status; "
    "the build id is abcdef1234567890 and the invoice is CAD $14,360.00."
)


def test_anchor_crumb_declares_the_current_wire_version():
    text = anchors_to_crumb(extract_anchors(SAMPLE))
    assert parse_crumb(text)["headers"]["v"] == WIRE_VERSION


def test_anchor_crumb_parses_with_the_reference_parser():
    """Hand-concatenated CRUMB was never checked against a parser at all."""
    parsed = parse_crumb(anchors_to_crumb(extract_anchors(SAMPLE)))
    assert parsed["headers"]["kind"] == "mem"
    assert "anchors" in parsed["sections"]
    assert "guardrails" in parsed["sections"]


def test_anchor_values_survive_into_the_rendered_crumb():
    text = anchors_to_crumb(extract_anchors(SAMPLE))
    assert "/srv/app/main.py" in text
    assert "abcdef1234567890" in text


def test_newlines_in_anchor_values_stay_escaped():
    """A raw newline would split one anchor line into two on reparse."""
    text = anchors_to_crumb(extract_anchors("see https://example.com/a\nand more"))
    anchors = parse_crumb(text)["sections"]["anchors"]
    assert all(line.startswith("- EXACT_") or not line.strip() for line in anchors)


@pytest.mark.parametrize("emitted", ["crumbs"])
def test_every_bundled_crumb_declares_the_current_version(tmp_path: Path, emitted: str):
    """The routed-summary emitter is the second place 1.3 was hardcoded."""
    spec = CounterfactualSpec.from_dict(counterfactual_payload())
    blocks = [ContextBlock.from_dict(b) if isinstance(b, dict) else b for b in spec.blocks]
    route_to_directory(blocks, tmp_path, RouterConfig(vision_allowed=False))

    files = list((tmp_path / emitted).glob("*.crumb"))
    assert files, "bundle emitted no crumbs to check"
    for path in files:
        parsed = parse_crumb(path.read_text(encoding="utf-8"))
        assert parsed["headers"]["v"] == WIRE_VERSION, f"{path.name} emits {parsed['headers']['v']}"


def test_no_hardcoded_begin_crumb_literals_remain():
    """The regression this file exists to prevent."""
    package = Path(__file__).resolve().parent.parent / "crumbcontext"
    offenders = []
    for path in package.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "BEGIN CRUMB" in line and "render_crumb" not in text[: text.index(line)]:
                offenders.append(f"{path.name}:{lineno}")
    assert not offenders, (
        f"hand-written CRUMB emission found at {offenders}; use crumb_core.render_crumb"
    )
