"""The JSON skillship writes is laid out as prettier lays it out.

The expectations below were checked with prettier 3 (`prettier --check`), so a
recipient who formats JSON with it gets no diff from a delivered manifest.
"""

from __future__ import annotations

import json

from skillship.build import canonical_json, json_text
from skillship.deliver import content_hash, sha256


def test_objects_break_and_short_arrays_stay_on_one_line():
    data = {
        "name": "acme-billing",
        "keywords": ["billing", "ledger"],
        "author": {"name": "ACME"},
        "dependencies": [],
        "metadata": {},
    }
    assert json_text(data) == (
        "{\n"
        '  "name": "acme-billing",\n'
        '  "keywords": ["billing", "ledger"],\n'
        '  "author": {\n'
        '    "name": "ACME"\n'
        "  },\n"
        '  "dependencies": [],\n'
        '  "metadata": {}\n'
        "}\n"
    )


def test_an_array_breaks_at_the_print_width_counting_its_comma():
    fits = ["x" * 63, "yy"]  # `  "k": [...]` is 80 columns wide
    assert json_text({"k": fits}).splitlines()[1] == f'  "k": {json.dumps(fits)}'
    # the same array with a comma after it is 81 columns wide
    assert json_text({"k": fits, "z": 1}).splitlines()[1:5] == [
        '  "k": [',
        f'    "{"x" * 63}",',
        '    "yy"',
        "  ],",
    ]


def test_an_array_of_objects_or_of_longer_arrays_breaks():
    assert json_text({"plugins": [{"name": "a"}], "empty": [{}]}) == (
        '{\n  "plugins": [\n    {\n      "name": "a"\n    }\n  ],\n  "empty": [{}]\n}\n'
    )
    assert json_text([[1, 2], [3, 4]]) == "[\n  [1, 2],\n  [3, 4]\n]\n"
    assert json_text([[1], [2]]) == "[[1], [2]]\n"


def test_keys_are_sorted_on_request_and_text_is_kept_or_escaped():
    assert (
        json_text({"b": "ü", "a": 1}, sort_keys=True) == '{\n  "a": 1,\n  "b": "ü"\n}\n'
    )
    assert '"\\u00fc"' in json_text({"b": "ü"}, ensure_ascii=True)


def test_a_plugin_manifests_hash_does_not_depend_on_its_layout():
    """A record written by an earlier version still matches the file it describes."""
    manifest = {"name": "acme-billing", "keywords": ["billing", "ledger"]}
    before = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode()
    path = "plugins/acme-billing/.claude-plugin/plugin.json"
    assert content_hash(path, before) == content_hash(
        path, json_text(manifest).encode()
    )
    assert content_hash(path, before) == sha256(canonical_json(manifest))
