from __future__ import annotations

from tracelore.git_engine.pysyntax import map_unchanged_lines

OLD = "import os\n\n\ndef f(a, b):\n    x = (a + b)\n    y = x * 2\n    return y\n"


def test_same_tree_maps_lines_across_layout_changes():
    new = "import os\n\n\ndef f(\n    a,\n    b,\n):\n    x = a + b\n    y = x * 2\n    return y\n"
    mapping, parsed = map_unchanged_lines(OLD, new, {8, 9, 10})
    assert parsed
    assert mapping == {8: 5, 9: 6, 10: 7}


def test_a_changed_statement_is_not_mapped_but_its_unchanged_siblings_are():
    new = OLD.replace("y = x * 2", "y = x * 3")
    assert map_unchanged_lines(OLD, new, {6}) == (None, True)
    assert map_unchanged_lines(OLD, new, {5}) == ({5: 5}, True)


def test_swapped_statements_are_not_the_same_code():
    new = OLD.replace("    x = (a + b)\n    y = x * 2\n", "    y = x * 2\n    x = (a + b)\n")
    assert map_unchanged_lines(OLD, new, {5})[0] is None


def test_insertions_elsewhere_dont_shift_the_alignment():
    new = OLD.replace("    return y\n", "    log(y)\n    return y\n").replace(
        "import os\n", "import os\nimport sys\n")
    assert map_unchanged_lines(OLD, new, {7}) == ({7: 6}, True)


def test_a_statement_moved_into_another_block_is_not_mapped():
    old = "for i in xs:\n    if i:\n        n += 1\n"
    new = "for i in xs:\n    if i:\n        pass\n    n += 1\n"
    assert map_unchanged_lines(old, new, {4})[0] is None


def test_unparseable_source_reports_not_parsed():
    assert map_unchanged_lines("print 'py2'\n", "print('py3')\n", {1}) == (None, False)
