"""A tree under git control is never claimed by the manifest beside it.

A sealed payload's manifest sits at the payload root, beside the tree it claims, so
payload detection probed the checkout's parent directory on every install. A
checkout that lives inside the real hermes home (the default install layout, a
dev-loop or worktree checkout under ``~/.hermes``) then read that home's state and
the suite's home_io_guard refused the I/O — the kanban-worker spawn and
file-write-safety families reddened on every run from such a checkout. The payload
builder ships trees without ``.git``, so a tree under git control is a source
checkout and its parent is not a payload root.
"""

from __future__ import annotations

import json
from pathlib import Path

from pm.environments import payload_command_dir, payload_venv


def _tree_claimed_by_a_manifest_beside_it(payload_root: Path) -> Path:
    tree = payload_root / "hermes-agent"
    tree.mkdir(parents=True)
    (payload_root / "manifest.json").write_text(json.dumps({
        "repo": "hermes-agent",
        "venv": "venv",
        "store": "tools",
        "runtime": {"commands": {"hermes": "bin/hermes"}},
    }), encoding="utf-8")
    return tree


def test_git_control_flips_the_manifest_beside_the_tree_from_a_claim_to_a_miss(tmp_path):
    payload_root = tmp_path / "payload"
    tree = _tree_claimed_by_a_manifest_beside_it(payload_root)
    assert payload_venv(tree) == (payload_root / "venv").resolve()
    assert payload_command_dir(tree) == (payload_root / "bin").resolve()

    (tree / ".git").mkdir()  # a plain clone
    assert payload_venv(tree) is None
    assert payload_command_dir(tree) is None

    (tree / ".git").rmdir()
    (tree / ".git").write_text("gitdir: ../elsewhere\n", encoding="utf-8")  # a worktree
    assert payload_venv(tree) is None
    assert payload_command_dir(tree) is None
