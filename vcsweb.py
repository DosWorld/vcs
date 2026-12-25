
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Web UI of vcs-server: HTML pages (repository list,
manual, directory, file, commit, file history) and the
snapshot ZIP. Pages return HTML or raise NotFound; the
HTTP handler in vcs-server.py sends them.
"""
from __future__ import annotations

import html
import time
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote

import vcsstore
from vcshidx import count_of, repo_count, repo_index
from vcsidx import IndexedZip
from vcshist import commit_diff, commit_info, history, load_tree
from vcsmd import markdown_to_html
from vcsops import memo, name_key, open_repo, repo_lock, spooled
from vcsvalid import (is_safe_path, is_safe_repo_name, is_sha,
                      peek, unpacked, unpacked_size)

VIEW_MAX = 1 << 20  # bytes of a file shown on a page


def _tree_children(tree: dict[str, str], prefix: str) -> tuple[list[str], list[tuple[str, str]]]:
    """(dirs, files) directly under prefix: "" for the
    root, "src/" for folder src."""
    dirs: set[str] = set()
    files: list[tuple[str, str]] = []
    for path in tree:
        if prefix and not path.startswith(prefix):
            continue
        rest = path[len(prefix):] if prefix else path
        if not rest:
            continue
        if "/" in rest:
            d = rest.split("/", 1)[0]
            dirs.add(d)
        else:
            files.append((rest, path))
    return sorted(dirs), sorted(files, key=lambda x: x[0].lower())


def _normalize_dir_path(raw: str) -> str:
    """Folder path as 'src/' or 'src/sub/' (from 'src',
    '/src/', 'src//sub')."""
    parts = [p for p in raw.replace("\\", "/").split("/") if p and p not in (".", "..")]
    return ("/".join(parts) + "/") if parts else ""


def _readme(files: list[tuple[str, str]], tree: dict,
            zf: zipfile.ZipFile) -> tuple[str, bytes] | None:
    """(name, first VIEW_MAX bytes) of README.md or
    README.txt among files ((name, path) of a folder).
    Call under the repo lock; render after it."""
    for name, path in files:
        if name.lower() in ("readme.md", "readme.txt"):
            try:
                raw, _ = peek(vcsstore.blocks(zf)(tree[path]),
                              VIEW_MAX)
            except (zlib.error, TypeError):
                return None
            return name, raw
    return None


def _render_readme(found: tuple[str, bytes] | None) -> str:
    """HTML of a README from _readme(), or ''."""
    if found is None:
        return ""
    name, raw = found
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    body = markdown_to_html(text) \
        if name.lower().endswith(".md") \
        else f"<pre><code>{html.escape(text)}</code></pre>"
    return ('<div class="readme"><h3 style="margin-top:0;">'
            f"{html.escape(name)}</h3>{body}</div>")


COPY_JS = """<script>
function copyCmd(btn) {
  var text = btn.previousElementSibling.textContent;
  function done() {
    btn.textContent = "Copied";
    setTimeout(function () { btn.textContent = "Copy"; }, 1500);
  }
  function fallback() {
    /* navigator.clipboard needs https or localhost */
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { if (document.execCommand("copy")) done(); } catch (e) {}
    document.body.removeChild(ta);
  }
  if (navigator.clipboard && window.isSecureContext)
    navigator.clipboard.writeText(text).then(done, fallback);
  else
    fallback();
}
</script>"""


def clone_box(cmd: str, style: str = "") -> str:
    """Clone command with a Copy button."""
    attr = f' style="{style}"' if style else ""
    return (f'<div class="clone-box"{attr}>'
            f'<span class="cmd">{html.escape(cmd)}</span>'
            '<button type="button" class="copy-btn" '
            'onclick="copyCmd(this)">Copy</button></div>')


def wrap_page(title: str, active_tab: str, body_html: str) -> str:
    repos_cls = "active" if active_tab == "repos" else ""
    manual_cls = "active" if active_tab == "manual" else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8;
    --code-bg: #0b1120;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.6;
  }}
  header {{
    background: var(--card); border-bottom: 1px solid var(--border);
    padding: 0 24px; display: flex; align-items: center; gap: 24px; height: 56px;
  }}
  header .brand {{ font-weight: 700; font-size: 18px; color: var(--accent); text-decoration: none; }}
  nav a {{
    color: var(--muted); text-decoration: none; padding: 16px 8px;
    border-bottom: 2px solid transparent; font-weight: 500;
  }}
  nav a:hover {{ color: var(--text); }}
  nav a.active {{ color: var(--text); border-bottom-color: var(--accent); }}
  main {{ max-width: 980px; margin: 32px auto; padding: 0 20px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 16px; }}
  .card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 18px; display: flex; flex-direction: column; gap: 10px;
  }}
  .card h2 {{ margin: 0; font-size: 18px; color: var(--accent); }}
  .card h2 a {{ color: var(--accent); text-decoration: none; }}
  .card h2 a:hover {{ text-decoration: underline; }}
  .meta {{ font-size: 13px; color: var(--muted); }}
  .badge {{
    display: inline-block; background: var(--code-bg); border: 1px solid var(--border);
    padding: 2px 8px; border-radius: 6px; font-family: monospace; font-size: 12px; color: var(--accent);
  }}
  .clone-box {{
    background: var(--code-bg); border: 1px solid var(--border); border-radius: 6px;
    padding: 6px 6px 6px 10px; font-family: monospace; font-size: 12px; white-space: nowrap;
    display: flex; align-items: center; gap: 8px;
  }}
  .clone-box .cmd {{ flex: 1; overflow-x: auto; }}
  .copy-btn {{
    background: var(--card); color: var(--accent); border: 1px solid var(--border);
    border-radius: 5px; padding: 3px 10px; font-size: 12px; cursor: pointer; flex: none;
  }}
  .copy-btn:hover {{ border-color: var(--accent); }}
  td.meta-col {{ white-space: nowrap; color: var(--muted); font-size: 13px; }}
  pre.diff .add {{ color: #4ade80; }}
  pre.diff .del {{ color: #f87171; }}
  pre.diff .hunk {{ color: var(--accent); }}
  .st-A {{ color: #4ade80; }} .st-D {{ color: #f87171; }} .st-M {{ color: #facc15; }}
  .diff-file h4 {{ margin: 18px 0 6px 0; }}
  .btn {{
    display: inline-block; background: var(--accent); color: #0f172a; font-weight: 600;
    padding: 6px 14px; border-radius: 6px; text-decoration: none; font-size: 13px;
  }}
  .btn:hover {{ opacity: 0.9; }}
  .panel {{
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 20px; margin-bottom: 20px;
  }}
  .manual {{
    background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 28px;
  }}
  .manual h1, .manual h2, .manual h3 {{ color: var(--accent); margin-top: 1.4em; }}
  .manual h1 {{ margin-top: 0; }}
  pre {{
    background: var(--code-bg); border: 1px solid var(--border); border-radius: 8px;
    padding: 14px; overflow-x: auto; font-size: 13px; line-height: 1.45;
  }}
  code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    background: var(--code-bg); padding: 2px 5px; border-radius: 4px; font-size: 0.9em;
  }}
  pre code {{ background: none; padding: 0; }}
  table {{ width: 100%; border-collapse: collapse; margin: 12px 0; font-size: 14px; }}
  th, td {{ border: 1px solid var(--border); padding: 8px 12px; text-align: left; }}
  th {{ background: var(--code-bg); color: var(--accent); }}
  .table-wrap {{ overflow-x: auto; margin: 12px 0; }}
  .table-wrap table {{ margin: 0; }}
  table.md td {{ vertical-align: top; }}
  table.md td:first-child {{ white-space: nowrap; }}
  table.md code {{ white-space: nowrap; }}
  a {{ color: var(--accent); }}
  td a {{ color: var(--accent); text-decoration: none; }}
  td a:hover {{ text-decoration: underline; }}
  hr {{ border: 0; border-top: 1px solid var(--border); margin: 24px 0; }}
  .empty {{
    background: var(--card); border: 1px dashed var(--border); border-radius: 10px;
    padding: 40px; text-align: center; color: var(--muted);
  }}
  .breadcrumbs {{ font-size: 14px; margin-bottom: 14px; color: var(--muted); }}
  .breadcrumbs a {{ color: var(--accent); text-decoration: none; }}
  .breadcrumbs a:hover {{ text-decoration: underline; }}
  .breadcrumbs .sep {{ margin: 0 6px; color: var(--muted); }}
  .readme {{
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 22px; margin-top: 20px;
  }}
  .readme h1, .readme h2, .readme h3 {{ color: var(--accent); }}
  .readme h3:first-child {{ color: var(--muted); font-size: 14px; font-weight: 500; margin-bottom: 14px; }}
</style>
</head>
<body>
<header>
  <a class="brand" href="/">vcs-server</a>
  <nav>
    <a class="{repos_cls}" href="/">Repositories</a>
    <a class="{manual_cls}" href="/manual">Manual</a>
  </nav>
</header>
<main>
{body_html}
</main>
{COPY_JS}
</body>
</html>"""


def _snap_file(zin, zout, blob: str, name: str) -> None:
    """Unpack a blob into a deflated snapshot entry by
    blocks (zip64: the size is not known in advance)."""
    info = zipfile.ZipInfo(name, time.localtime()[:6])
    info.compress_type = zipfile.ZIP_DEFLATED
    with zout.open(info, "w", force_zip64=True) as w:
        for chunk in unpacked(blob, vcsstore.blocks(zin)(blob)):
            w.write(chunk)


RECENT = 20  # commits listed on the repo page


def _walk(zf: zipfile.ZipFile, count=None) -> dict:
    """Head, last message and time, commit count, the
    RECENT newest commits and the HEAD tree hash of an
    open repo ZIP. count(head): the commit count, or
    None to count by a whole history walk."""
    head = vcsstore.read_head(zf)
    out = {"head": head, "last_msg": "No commits yet",
           "last_time": "\u2014", "commit_count": 0,
           "commits": [], "tree_sha": ""}
    known = count(head) if count and head else None
    for sha, c in history(vcsstore.getter(zf), head):
        if not out["commit_count"]:
            out.update(last_msg=c["message"], tree_sha=c["tree"],
                       last_time=c.get("timestamp", "\u2014"))
        if out["commit_count"] < RECENT:
            out["commits"].append(commit_info(sha, c))
        out["commit_count"] += 1
        if known is not None and out["commit_count"] >= RECENT:
            break
    if head and not out["commit_count"]:
        out["last_msg"] = "Corrupted commit object"
    elif known is not None:
        out["commit_count"] = known
    return out


def _summary(zpath: Path, opener, tree: bool, count) -> dict:
    """_walk() of zpath opened by opener, with name and
    size; tree: also the HEAD tree (path -> blob);
    count(zpath, zf, head): see _walk."""
    info = {"name": zpath.stem, "head": "", "commits": [],
            "size_kb": round(zpath.stat().st_size / 1024, 1),
            "commit_count": 0, "last_time": "\u2014",
            "tree": {}}
    if zipfile.is_zipfile(zpath):
        with opener(zpath) as zf:
            info.update(_walk(zf, lambda h: count(zpath, zf, h)))
            if tree:
                info["tree"] = load_tree(vcsstore.getter(zf),
                                         info["tree_sha"])
    else:
        info["last_msg"] = ("Corrupted archive (remove or "
                            "push --force)")
    info["short_head"] = info["head"][:8] or "empty"
    return info


def get_repo_details(zpath: Path) -> dict:
    """Summary, RECENT commits and HEAD tree of a repo;
    computed once per archive version (cached with the
    open archive)."""
    return memo(zpath, "details", lambda: _summary(
        zpath, open_repo, True, repo_count))


_SUMMARIES: dict[str, tuple[tuple, dict]] = {}


def repo_summary(zpath: Path) -> dict:
    """Dashboard card data, kept per archive version
    (a few hundred bytes); read with an IndexedZip not
    kept in the archive cache; the commit count from the
    index file if it is of HEAD. Call under the repo
    lock."""
    st = zpath.stat()
    stamp, key = (st.st_mtime_ns, st.st_size), name_key(zpath)
    entry = _SUMMARIES.get(key)
    if entry is None or entry[0] != stamp:
        info = _summary(zpath, IndexedZip, False,
                        lambda z, _, h: count_of(z, h))
        del info["commits"], info["tree"]
        entry = _SUMMARIES[key] = (stamp, info)
    return entry[1]


CACHE_MAX = 100_000
FILE_HISTORY = 16
HISTORY_PAGE = 50
_SIZE_CACHE: dict[str, int] = {}
def file_stats(zpath: Path, zf: zipfile.ZipFile, head: str,
               files: dict[str, str]) -> dict[str, dict]:
    """Path -> size + last change for files {path: blob}.
    Sizes are cached by blob hash (immutable objects)."""
    sizes = vcsstore.blocks(zf)
    index = repo_index(zpath, zf, head)
    out = {}
    for path, blob in files.items():
        size = _SIZE_CACHE.get(blob)  # shared by threads
        if size is None:
            try:
                size = unpacked_size(sizes(blob) or ())
            except zlib.error:
                size = -1
            if len(_SIZE_CACHE) >= CACHE_MAX:
                _SIZE_CACHE.clear()
            _SIZE_CACHE[blob] = size
        out[path] = {"size": size,
                     **(index.get(path) or [{}])[0]}
    return out


def fmt_size(n: int) -> str:
    if n < 0:
        return "?"
    if n < 1024:
        return f"{n} B"
    if n < 1 << 20:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1 << 20):.1f} MB"


def diff_html(lines: list[str]) -> str:
    """Unified diff lines, colored by their first char."""
    cls = {"+": "add", "-": "del", "@": "hunk"}
    return ('<pre class="diff"><code>' + "\n".join(
        f'<span class="{cls.get(ln[:1], "")}">{html.escape(ln)}</span>'
        for ln in lines) + "</code></pre>")


def page_header(repo: str, title: str, sub: str = "") -> str:
    """Back link to the repo and the page title."""
    sub_html = f'<div class="meta">{html.escape(sub)}</div>' \
        if sub else ""
    return (f'<div style="margin-bottom:12px;"><a href="/repo/'
            f'{html.escape(repo)}" style="color:var(--accent); '
            f'text-decoration:none;">&larr; Back to '
            f'{html.escape(repo)}</a><h2 style="margin:8px 0 0 0;">'
            f'{html.escape(title)}</h2>{sub_html}</div>')


def commit_link(repo: str, sha: str, n: int = 10) -> str:
    if not sha:
        return ""
    return (f'<a href="/commit/{html.escape(repo)}/{html.escape(sha)}">'
            f"<code>{html.escape(sha[:n])}</code></a>")


def commits_table(repo: str, commits: list[dict]) -> str:
    """Commit, Date, Author, Message table."""
    if not commits:
        return "<p class='meta'>No commits yet.</p>"
    rows = "".join(
        f"<tr><td>{commit_link(repo, c['hash'])}"
        f"</td><td>{html.escape(c['timestamp'])}</td>"
        f"<td>{html.escape(c['author'])}</td>"
        f"<td>{html.escape(c['message'])}</td></tr>"
        for c in commits)
    return ("<table><thead><tr><th>Commit</th><th>Date</th>"
            "<th>Author</th><th>Message</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>")


class NotFound(Exception):
    """A page that does not exist: answered with 404."""


def _repo_zip(storage: Path, repo: str) -> Path:
    path = storage / f"{repo}.zip"
    if not path.exists() or not zipfile.is_zipfile(path):
        raise NotFound("Repository not found")
    return path


def index_page(storage: Path, base: str) -> str:
    """All repositories as cards; base: scheme://host."""
    cards = []
    for zpath in sorted(storage.glob("*.zip")):
        if not is_safe_repo_name(zpath.stem):
            continue
        with repo_lock(zpath.stem).read():
            info = repo_summary(zpath)
        clone_cmd = f"vcs clone {base}/{info['name']}"
        cards.append(f"""
        <div class="card">
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <h2><a href="/repo/{html.escape(info['name'])}">{html.escape(info['name'])}</a></h2>
            <span class="badge">{html.escape(info['short_head'])}</span>
          </div>
          <div>{html.escape(info['last_msg'])}</div>
          <div class="meta">Commits: {info['commit_count']} &bull; Size: {info['size_kb']} KB &bull; Updated: {html.escape(info['last_time'])}</div>
          {clone_box(clone_cmd)}
        </div>
        """)
    if cards:
        body = f'<h1 style="margin-top:0;">Repositories ({len(cards)})</h1><div class="grid">{"".join(cards)}</div>'
    else:
        body = '<div class="empty"><h2>No repositories yet</h2><p>Push your first project using <code>vcs push</code> to see it appear here.</p></div>'
    return wrap_page("Repositories — vcs-server", "repos", body)


def manual_page(manual: Path) -> str:
    if manual.exists():
        rendered = markdown_to_html(manual.read_text(encoding="utf-8"))
        body = f'<div class="manual">{rendered}</div>'
    else:
        body = f'<div class="empty"><h2>MANUAL.md not found</h2><p>Place <code>MANUAL.md</code> at <code>{html.escape(str(manual.resolve()))}</code>.</p></div>'
    return wrap_page("Manual — vcs-server", "manual", body)


def repo_page(storage: Path, repo_name: str, query: dict,
              base: str) -> str:
    """Files of a directory of HEAD, README, commits."""
    zip_path = _repo_zip(storage, repo_name)
    prefix = _normalize_dir_path(query.get("path", [""])[0])
    with repo_lock(repo_name).read():
        info = get_repo_details(zip_path)
        tree = info["tree"]
        readme = None
        dirs, files = _tree_children(tree, prefix)
        stats = {}
        if tree:
            with open_repo(zip_path) as zf:
                readme = _readme(files, tree, zf)
                stats = file_stats(
                    zip_path, zf, info["head"],
                    {fp: tree[fp] for _, fp in files})
    if prefix and not any(p.startswith(prefix) for p in tree):
        raise NotFound("Directory not found")
    readme_html = _render_readme(readme)

    clone_cmd = f"vcs clone {base}/{repo_name}"
    crumbs = [f'<a href="/repo/{html.escape(repo_name)}">{html.escape(repo_name)}</a>']
    if prefix:
        acc = ""
        for part_name in prefix.rstrip("/").split("/"):
            acc += part_name + "/"
            crumbs.append(
                f'<a href="/repo/{html.escape(repo_name)}?path={quote(acc)}">{html.escape(part_name)}</a>'
            )
    breadcrumbs = '<div class="breadcrumbs">' + ' <span class="sep">/</span> '.join(crumbs) + '</div>'

    rows = []
    for d in dirs:
        d_path = prefix + d + "/"
        rows.append(
            f'<tr><td>📁 <a href="/repo/{html.escape(repo_name)}?path={quote(d_path)}">{html.escape(d)}/</a></td>'
            + '<td class="meta-col"></td>' * 4 + '</tr>'
        )
    for fname, fpath in files:
        view_url = f"/blob/{repo_name}?path={quote(fpath)}"
        st = stats.get(fpath, {})
        meta = (html.escape(fmt_size(st.get("size", -1))),
                html.escape(st.get("timestamp", "")),
                commit_link(repo_name, st.get("hash", ""), 8),
                html.escape(st.get("author", "")))
        rows.append(
            f'<tr><td>📄 <a href="{html.escape(view_url)}">{html.escape(fname)}</a></td>'
            + "".join(f'<td class="meta-col">{m}</td>'
                      for m in meta) + '</tr>'
        )

    if rows:
        files_html = (
            f"<table><thead><tr><th>{html.escape(prefix) if prefix else '/'} "
            f"&bull; {len(dirs)} dirs, {len(files)} files</th>"
            "<th>Size</th><th>Date</th><th>Commit</th><th>Author</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
        )
    else:
        files_html = "<p class='meta'>This folder is empty.</p>"

    commits_html = commits_table(repo_name, info["commits"])

    body = f"""
    <div class="panel">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">
        <div>
          <h1 style="margin:0; color:var(--accent);">{html.escape(repo_name)}</h1>
          <div class="meta">HEAD: <code>{html.escape(info['short_head'])}</code> &bull; Commits: {info['commit_count']} &bull; Archive: {info['size_kb']} KB</div>
        </div>
        <a class="btn" href="/snapshot/{html.escape(repo_name)}">Download Snapshot (.zip)</a>
      </div>
      {clone_box(clone_cmd, "margin-top:14px;")}
    </div>
    <div class="panel">
      {breadcrumbs}
      {files_html}
      {readme_html}
    </div>
    <div class="panel"><h3 style="margin-top:0;">Recent Commits</h3>{commits_html}</div>
    """
    return wrap_page(f"{repo_name} — vcs-server", "repos", body)


def blob_page(storage: Path, repo_name: str, query: dict) -> str:
    """A file of HEAD (first VIEW_MAX bytes) + history."""
    req_path = query.get("path", [""])[0]
    if not req_path:
        raise NotFound("File not found")
    zip_path = _repo_zip(storage, repo_name)
    with repo_lock(repo_name).read():
        info = get_repo_details(zip_path)
        blob_hash = info["tree"].get(req_path)
        if not blob_hash:
            raise NotFound("File not in HEAD")
        with open_repo(zip_path) as zf:
            raw, cut = peek(vcsstore.blocks(zf)(
                blob_hash) or (), VIEW_MAX)
            changes = repo_index(zip_path, zf,
                                 info["head"]).get(req_path, [])

    history_link = (
        f'<p><a href="/history/{html.escape(repo_name)}?path={quote(req_path)}">'
        f"All history ({len(changes)} commits)</a></p>"
        if len(changes) > FILE_HISTORY else "")
    try:
        text = raw.decode("utf-8")
        numbered = "\n".join(
            f"{i:>4} | {html.escape(line)}" for i, line in enumerate(text.splitlines(), 1)
        )
        content_html = f"<pre><code>{numbered}</code></pre>"
    except UnicodeDecodeError:
        content_html = "<p class='meta'>Binary file.</p>"
    if cut:
        content_html = (
            f"<p class='meta'>Large file: only the "
            f"first {fmt_size(VIEW_MAX)} is shown."
            f"</p>{content_html}")

    body = f"""
    <div class="panel">
      {page_header(repo_name, req_path)}
      {content_html}
    </div>
    <div class="panel"><h3 style="margin-top:0;">History (last {FILE_HISTORY} changes)</h3>{commits_table(repo_name, changes[:FILE_HISTORY])}{history_link}</div>
    """
    return wrap_page(f"{req_path} — {repo_name}", "repos", body)


def commit_page(storage: Path, repo_name: str, sha: str) -> str:
    """Commit metadata, changed files and diffs."""
    if not is_sha(sha):
        raise NotFound("Commit not found")
    zip_path = _repo_zip(storage, repo_name)
    with repo_lock(repo_name).read():
        with open_repo(zip_path) as zf:
            d = commit_diff(vcsstore.getter(zf), sha,
                            vcsstore.blocks(zf))
    if d is None:
        raise NotFound("Commit not found")
    c, files = d["commit"], d["files"]
    e = html.escape
    meta = "".join(
        f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in (
            ("Commit", f"<code>{e(sha)}</code>"),
            ("Parent", commit_link(repo_name, d["parent"])
             or "(none)"),
            ("Author", e(c["author"])),
            ("Date", e(c["timestamp"])),
            ("Message", e(c["message"]))))
    rows = "".join(
        f'<tr><td class="st-{f["status"]}">{f["status"]}</td>'
        f'<td><a href="#f{i}">{e(f["path"])}</a></td>'
        f'<td class="meta-col st-A">+{f["add"]}</td>'
        f'<td class="meta-col st-D">&minus;{f["del"]}</td></tr>'
        for i, f in enumerate(files))
    files_html = (
        "<table><thead><tr><th></th><th>File</th><th>+</th>"
        f"<th>&minus;</th></tr></thead><tbody>{rows}</tbody></table>"
        if files else "<p class='meta'>No file changes.</p>")
    diffs = "".join(
        f'<div class="diff-file" id="f{i}"><h4>'
        f'<span class="st-{f["status"]}">{f["status"]}</span> '
        f'{e(f["path"])} <a class="meta" href="/history/'
        f'{e(repo_name)}?path={quote(f["path"])}">history</a></h4>'
        + (diff_html(f["lines"]) if f["lines"] else "")
        + (f'<p class="meta">{e(f["note"])}</p>' if f["note"] else "")
        + "</div>" for i, f in enumerate(files))
    body = f"""
        <div class="panel">
          {page_header(repo_name, c["message"] or sha[:10], "Commit")}
          <table class="md">{meta}</table>
        </div>
        <div class="panel">{files_html}{diffs}</div>
        """
    return wrap_page(f"{sha[:10]} — {repo_name}", "repos", body)


def history_page(storage: Path, repo_name: str, query: dict) -> str:
    """Full history of one file, HISTORY_PAGE per page."""
    req_path = query.get("path", [""])[0]
    try:
        page = max(1, int(query.get("page", ["1"])[0]))
    except ValueError:
        page = 1
    zip_path = _repo_zip(storage, repo_name)
    with repo_lock(repo_name).read():
        with open_repo(zip_path) as zf:
            head = vcsstore.read_head(zf)
            commits = repo_index(zip_path, zf, head).get(req_path)
    if not commits:
        raise NotFound("No history for this path")
    pages = (len(commits) + HISTORY_PAGE - 1) // HISTORY_PAGE
    page = min(page, pages)
    first = (page - 1) * HISTORY_PAGE
    shown = commits[first:first + HISTORY_PAGE]

    def link(n: int, text: str) -> str:
        return (f'<a href="/history/{html.escape(repo_name)}?path='
                f'{quote(req_path)}&amp;page={n}">{text}</a>')
    nav = " &bull; ".join(
        ([link(page - 1, "&larr; Newer")] if page > 1 else [])
        + [f"Commits {first + 1}&ndash;{first + len(shown)} "
           f"of {len(commits)}"]
        + ([link(page + 1, "Older &rarr;")] if page < pages else []))
    body = f"""
        <div class="panel">
          {page_header(repo_name, req_path, "History")}
          <p class="meta">{nav}</p>
          {commits_table(repo_name, shown)}
        </div>
        """
    return wrap_page(f"History of {req_path} — {repo_name}", "repos", body)


def snapshot(storage: Path, repo_name: str):
    """HEAD files as a deflated ZIP in a spooled temp
    file (the caller sends and closes it)."""
    zip_path = _repo_zip(storage, repo_name)

    def fill(spool):
        with repo_lock(repo_name).read():
            info = get_repo_details(zip_path)
            with open_repo(zip_path) as zin, \
                    zipfile.ZipFile(spool, "w",
                                    zipfile.ZIP_DEFLATED) as zout:
                for fpath, blob in info["tree"].items():
                    if is_safe_path(fpath):
                        _snap_file(zin, zout, blob,
                                   f"{repo_name}/{fpath}")
    return spooled(fill)
