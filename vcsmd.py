
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Small Markdown to HTML renderer for vcs-server.

Supports: ATX headings, paragraphs (consecutive lines
are joined), fenced code (also inside list items),
nested ordered/unordered lists, "---" rules and GFM
tables (separator row required, alignment, escaped
"\\|", pipes inside code spans, ragged rows). Inline:
code spans, **bold**, *italic*, [links](url), and
backslash escapes. All text is HTML-escaped.
"""
from __future__ import annotations

import html
import re

_ESC = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|<>])")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITAL = re.compile(r"(?<![\w*])\*([^*\s](?:[^*]*[^*\s])?)\*"
                   r"(?![\w*])")
_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")
_SEP_CELL = re.compile(r":?-+:?")
_UL = re.compile(r"^( *)[-*+]\s+(.*)$")
_OL = re.compile(r"^( *)(\d+)[.)]\s+(.*)$")
_FENCE = re.compile(r"^( *)(```|~~~)")
SAFE_SCHEMES = ("http", "https", "mailto")


def _link(m: re.Match) -> str:
    url = m.group(2)
    # browsers drop control chars and spaces in a scheme
    bare = re.sub(r"[\x00-\x20\x7f]", "", html.unescape(url))
    sch = _SCHEME.match(bare)
    if sch and sch.group(1).lower() not in SAFE_SCHEMES:
        return m.group(0)
    return f'<a href="{url}">{m.group(1)}</a>'


def _fmt(text: str) -> str:
    """Format text that contains no code spans."""
    keep: list[str] = []

    def stash(m: re.Match) -> str:
        keep.append(html.escape(m.group(1)))
        return f"\x00{len(keep) - 1}\x00"

    s = html.escape(_ESC.sub(stash, text), quote=True)
    s = _LINK.sub(_link, s)
    s = _BOLD.sub(r"<strong>\1</strong>", s)
    s = _ITAL.sub(r"<em>\1</em>", s)
    return re.sub(r"\x00(\d+)\x00",
                  lambda m: keep[int(m.group(1))], s)


_TICKS = re.compile(r"`+")


def _run(s: str, i: int) -> int:
    """Length of the backtick run starting at s[i]."""
    return _TICKS.match(s, i).end() - i


def _closers(s: str) -> dict[int, int]:
    """Start of each backtick run -> end of the next run
    of the same length (its closing run): one pass, so
    rendering stays linear in the text size."""
    nearest, out = {}, {}
    for m in reversed(list(_TICKS.finditer(s))):
        n = m.end() - m.start()
        if n in nearest:
            out[m.start()] = nearest[n]
        nearest[n] = m.end()
    return out


def _code_span(s: str, i: int, closers: dict) -> int:
    """End index of a code span opening at s[i], or -1
    (closers: _closers(s)). An opening inside a run
    (after an escaped backtick) is searched directly."""
    if i == 0 or s[i - 1] != "`":
        return closers.get(i, -1)
    n = _run(s, i)
    run = s[i:i + n]
    j = s.find(run, i + n)
    while j != -1:
        k = j + n
        if (k >= len(s) or s[k] != "`") and s[j - 1] != "`":
            return k
        j = s.find(run, k)
    return -1


def render_inline(text: str) -> str:
    """Code spans become placeholders, the rest is
    formatted as a whole, then code is restored."""
    codes: list[str] = []
    out, pos, i, closers = [], 0, 0, _closers(text)
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            i += 2
        elif text[i] != "`":
            i += 1
        elif (end := _code_span(text, i, closers)) == -1:
            i += _run(text, i)
        else:
            n = _run(text, i)
            codes.append(html.escape(
                text[i + n:end - n].strip()))
            out += [text[pos:i], f"\x01{len(codes) - 1}\x01"]
            pos = i = end
    out.append(text[pos:])
    return re.sub(r"\x01(\d+)\x01",
                  lambda m: f"<code>{codes[int(m.group(1))]}"
                  "</code>", _fmt("".join(out)))


def split_row(line: str) -> list[str]:
    """Split a table row; "\\|" and code spans keep "|"."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, cur, i, closers = [], [], 0, _closers(s)
    while i < len(s):
        ch = s[i]
        if ch == "\\" and s[i + 1:i + 2] == "|":
            cur.append("|")
            i += 2
        elif ch == "`" and (end := _code_span(s, i, closers)) != -1:
            cur.append(s[i:end].replace("\\|", "|"))
            i = end
        elif ch == "|":
            cells.append("".join(cur).strip())
            cur = []
            i += 1
        else:
            cur.append(ch)
            i += 1
    cells.append("".join(cur).strip())
    return cells


def _aligns(line: str, width: int) -> list[str] | None:
    """Alignments of a separator row, or None."""
    if "-" not in line:
        return None
    cells = split_row(line)
    if len(cells) != width or \
            not all(_SEP_CELL.fullmatch(c) for c in cells):
        return None
    return ["center" if c[0] == c[-1] == ":" else
            "right" if c[-1] == ":" else
            "left" if c[0] == ":" else "" for c in cells]


def _table(head, aligns, rows) -> str:
    def tr(cells, tag):
        cells = (cells + [""] * len(aligns))[:len(aligns)]
        return "<tr>" + "".join(
            f"<{tag}"
            + (f' style="text-align:{a}"' if a else "")
            + f">{render_inline(c)}</{tag}>"
            for c, a in zip(cells, aligns)) + "</tr>"
    body = "".join(tr(r, "td") for r in rows)
    return ('<div class="table-wrap"><table class="md">'
            f"<thead>{tr(head, 'th')}</thead>"
            f"<tbody>{body}</tbody></table></div>")


class _Renderer:
    def __init__(self, lines: list[str]):
        self.lines = lines
        self.out: list[str] = []
        self.para: list[str] = []
        self.lists: list[tuple[int, str]] = []

    def flush(self) -> None:
        if not self.para:
            return
        text = render_inline(" ".join(self.para))
        self.out.append(text if self.lists else f"<p>{text}</p>")
        self.para = []

    def close_lists(self, indent: int = -1) -> None:
        self.flush()
        while self.lists and self.lists[-1][0] > indent:
            self.out.append(f"</li></{self.lists.pop()[1]}>")

    def item(self, indent, tag, text, start="1") -> None:
        self.close_lists(indent)
        top = self.lists[-1] if self.lists else None
        if top and top[0] == indent and top[1] != tag:
            self.out.append(f"</li></{self.lists.pop()[1]}>")
            top = self.lists[-1] if self.lists else None
        if top and top[0] == indent:
            self.out.append("</li><li>")
        else:
            attr = f' start="{start}"' \
                if tag == "ol" and start != "1" else ""
            self.out.append(f"<{tag}{attr}><li>")
            self.lists.append((indent, tag))
        self.para = [text]

    def fence(self, i: int, indent: int, mark: str) -> int:
        self.flush()
        body = []
        i += 1
        while i < len(self.lines):
            ln = self.lines[i]
            if ln.strip().startswith(mark):
                break
            pad = len(ln) - len(ln.lstrip(" "))
            body.append(html.escape(ln[min(pad, indent):]))
            i += 1
        self.out.append("<pre><code>" + "\n".join(body)
                        + "</code></pre>")
        return i + 1

    def run(self) -> str:
        lines, i = self.lines, 0
        while i < len(lines):
            line = lines[i].rstrip()
            s = line.strip()
            indent = len(line) - len(line.lstrip(" "))
            f = _FENCE.match(line)
            if f:
                if indent == 0:
                    self.close_lists()
                i = self.fence(i, indent, f.group(2))
                continue
            i += 1
            if not s:
                self.flush()
                continue
            ul, ol = _UL.match(line), _OL.match(line)
            if ul:
                self.item(len(ul.group(1)), "ul", ul.group(2))
                continue
            if ol:
                self.item(len(ol.group(1)), "ol", ol.group(3),
                          ol.group(2))
                continue
            if self.lists and indent > 0:
                self.para.append(s)
                continue
            if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", s):
                self.close_lists()
                self.out.append("<hr>")
                continue
            h = re.match(r"(#{1,6})\s+(.*?)(?:\s+#+)?\s*$", s)
            if h:
                self.close_lists()
                n = len(h.group(1))
                self.out.append(
                    f"<h{n}>{render_inline(h.group(2))}</h{n}>")
                continue
            if "|" in s and i < len(lines):
                head = split_row(s)
                aligns = _aligns(lines[i], len(head))
                if aligns is not None:
                    self.close_lists()
                    rows = []
                    i += 1
                    while i < len(lines) and lines[i].strip() \
                            and "|" in lines[i]:
                        rows.append(split_row(lines[i]))
                        i += 1
                    self.out.append(_table(head, aligns, rows))
                    continue
            if self.lists:
                self.close_lists()
            self.para.append(s)
        self.close_lists()
        return "\n".join(self.out)


def markdown_to_html(md_text: str) -> str:
    # \x00 and \x01 mark placeholders while rendering
    md_text = md_text.replace("\x00", "").replace("\x01", "")
    return _Renderer(md_text.splitlines()).run()
