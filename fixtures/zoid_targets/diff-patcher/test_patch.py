import pytest

from diffparse import DiffError, parse_unified
from patcher import PatchError, apply

BASE = "".join(f"line{i}\n" for i in range(1, 21))

DIFF = """--- a/f.txt
+++ b/f.txt
@@ -2,3 +2,4 @@
 line2
-line3
+LINE3
+inserted
 line4
@@ -10 +11 @@
-line10
+LINE10
@@ -15,2 +16,1 @@
 line15
-line16
"""


def test_parse_counts_default_to_one():
    h = parse_unified(DIFF)
    assert [(x["old_start"], x["old_count"], x["new_start"], x["new_count"]) for x in h] == \
        [(2, 3, 2, 4), (10, 1, 11, 1), (15, 2, 16, 1)]


def test_parse_rejects_wrong_header_count():
    with pytest.raises(DiffError):
        parse_unified("@@ -1,3 +1,3 @@\n a\n-b\n+B\n")


def test_apply_top_down_with_cumulative_shift():
    out = apply(BASE, parse_unified(DIFF))
    lines = out.splitlines()
    assert lines[1:5] == ["line2", "LINE3", "inserted", "line4"]
    assert "LINE10" in lines and "line10" not in lines
    assert "line16" not in lines and lines[-1] == "line20" and out.endswith("\n")


def test_cumulative_shift_is_exact_without_offset_search():
    d2 = "@@ -1,1 +1,6 @@\n line1\n+a\n+b\n+c\n+d\n+e\n@@ -10,1 +15,1 @@\n-line10\n+TEN\n"
    out = apply(BASE, parse_unified(d2), max_offset=0)
    assert out.splitlines()[14] == "TEN"


def test_context_offset_matching():
    shifted = "header\nheader2\n" + BASE           # everything moved down by 2
    out = apply(shifted, parse_unified(DIFF), max_offset=3)
    assert "LINE3" in out and "LINE10" in out
    with pytest.raises(PatchError):
        apply("x\n" * 5 + BASE, parse_unified(DIFF), max_offset=3)


def test_failure_is_all_or_nothing_and_dry_run_is_pure():
    bad = BASE.replace("line15\n", "changed\n")
    with pytest.raises(PatchError, match="hunk 3"):
        apply(bad, parse_unified(DIFF))
    assert apply(BASE, parse_unified(DIFF), dry_run=True) == BASE


def test_no_newline_marker_and_preserved_trailing_state():
    d = "@@ -1,2 +1,2 @@\n a\n-b\n\\ No newline at end of file\n+B\n\\ No newline at end of file\n"
    assert apply("a\nb", parse_unified(d)) == "a\nB"
