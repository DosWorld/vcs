"""
Unit tests for vcsmd (Markdown renderer).
Run: python3 -m unittest discover -s tests
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vcsmd import (markdown_to_html as md,  # noqa: E402
                   render_inline, split_row)


def cells(html, tag="td"):
    return re.findall(rf"<{tag}(?: [^>]*)?>(.*?)</{tag}>", html)


class Tables(unittest.TestCase):
    def test_escaped_pipe_and_code(self):
        self.assertEqual(
            split_row(r"| `a [x\|y]` | b \| c | `p|q` |"),
            ["`a [x|y]`", "b | c", "`p|q`"])
        h = md("| A | B |\n|---|---|\n"
               r"| `t [s\|--c]` | d |")
        self.assertEqual(cells(h),
                         ["<code>t [s|--c]</code>", "d"])

    def test_no_outer_pipes(self):
        h = md("a | b\n--|--\n1 | 2")
        self.assertEqual(cells(h, "th"), ["a", "b"])
        self.assertEqual(cells(h), ["1", "2"])

    def test_alignment(self):
        h = md("|a|b|c|d|\n|:--|:-:|--:|---|\n|1|2|3|4|")
        self.assertIn('<td style="text-align:left">1', h)
        self.assertIn('<td style="text-align:center">2', h)
        self.assertIn('<td style="text-align:right">3', h)
        self.assertIn("<td>4</td>", h)

    def test_separator_required(self):
        h = md("| a | b |\n| c | d |")
        self.assertNotIn("<table", h)

    def test_ragged_rows(self):
        h = md("|a|b|\n|-|-|\n|1|\n|1|2|3|")
        self.assertEqual(cells(h), ["1", "", "1", "2"])

    def test_wrapper(self):
        self.assertIn(
            '<div class="table-wrap"><table class="md"',
            md("|a|\n|-|\n|1|"))

    def test_manual_has_no_raw_backticks(self):
        text = (ROOT / "MANUAL.md").read_text(encoding="utf-8")
        h = md(text)
        self.assertNotIn("`", re.sub(
            r"<pre><code>.*?</code></pre>", "", h, flags=re.S))
        for row in re.findall(r"<tbody>(.*?)</tbody>", h):
            widths = {len(cells(r)) for r in
                      re.findall(r"<tr>.*?</tr>", row)}
            self.assertEqual(len(widths), 1)


class Inline(unittest.TestCase):
    def test_code_is_literal(self):
        self.assertEqual(render_inline("`**x**`"),
                         "<code>**x**</code>")

    def test_bold_around_code(self):
        self.assertEqual(render_inline("**`a`:**"),
                         "<strong><code>a</code>:</strong>")

    def test_links(self):
        self.assertEqual(render_inline("[a](https://x/?q&r)"),
                         '<a href="https://x/?q&amp;r">a</a>')
        self.assertNotIn("href",
                         render_inline("[a](javascript:x)"))
        for url in ("\x02javascript:x", " javascript:x",
                    "java\x01script:x", "JavaScript:x"):
            self.assertNotIn("href",
                             render_inline(f"[a]({url})"), url)

    def test_escape_html_and_backslash(self):
        self.assertEqual(render_inline(r"<b> \*n\*"),
                         "&lt;b&gt; *n*")

    def test_italic(self):
        self.assertEqual(render_inline("*a b*"), "<em>a b</em>")
        self.assertEqual(render_inline("2 * 3 * 4"),
                         "2 * 3 * 4")


class Blocks(unittest.TestCase):
    def test_paragraph_join(self):
        self.assertEqual(md("one\ntwo\n\nthree"),
                         "<p>one two</p>\n<p>three</p>")

    def test_nested_lists_and_code(self):
        h = md("1. a\n   * b\n     ```\n     x\n     ```\n2. c")
        self.assertEqual(h.count("<ol>"), 1)
        self.assertIn("<ul><li>", h)
        self.assertIn("<pre><code>x</code></pre>", h)
        self.assertTrue(h.endswith("</li></ol>"))

    def test_heading_hr_fence(self):
        h = md("# T #\n---\n```\n<a>\n```")
        self.assertEqual(
            h, "<h1>T</h1>\n<hr>\n<pre><code>&lt;a&gt;"
               "</code></pre>")
        self.assertEqual(md("# Learn C#"), "<h1>Learn C#</h1>")
        self.assertEqual(md("## A ##"), "<h2>A</h2>")


if __name__ == "__main__":
    unittest.main()
