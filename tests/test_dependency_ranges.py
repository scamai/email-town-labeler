"""The declared dependency ranges must exclude releases the code cannot run on."""

import re
import sys
from pathlib import Path

from packaging.requirements import Requirement

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_every_tokenizers_range_excludes_1x():
    # 1.0 removed Tokenizer.enable_truncation / enable_padding / encode_batch, which both ONNX backends call.
    # Checked from pyproject so it holds in the CI lanes that do not install the [onnx] extra.
    extras = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    ranges = [Requirement(r) for reqs in extras.values() for r in reqs if re.match(r"tokenizers\b", r)]
    assert ranges, "no extra declares tokenizers; update this test with the ONNX backends"
    for r in ranges:
        assert r.specifier.contains("0.23.3"), r
        assert not r.specifier.contains("1.0.0") and not r.specifier.contains("1.0.1"), r
