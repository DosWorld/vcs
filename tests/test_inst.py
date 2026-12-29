"""
MANUAL.md section 2 (installation) names binaries and
files that exist; 'vcs version' prints the version of
the sources.
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from clicmd import client  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TARGETS = {"win64": ".exe", "linux64": "", "macos64": ""}
PROGRAMS = ("vcs", "vcs-server", "vcs-export")


def section() -> str:
    text = (ROOT / "MANUAL.md").read_text(encoding="utf-8")
    return text[text.index("## 2. Installation"):
                text.index("## 3.")]


class Install(unittest.TestCase):
    def test_binaries_exist(self):
        for target, suffix in TARGETS.items():
            for name in PROGRAMS:
                path = f"bin/{target}/{name}{suffix}"
                self.assertTrue((ROOT / path).is_file(), path)
                self.assertIn(f"`bin/{target}/`", section())

    def test_named_files_exist(self):
        part = section()
        names = set(re.findall(r"`([\w.-]+\.md)`", part))
        self.assertIn("MANUAL.md", names)
        for name in names:
            self.assertTrue((ROOT / name).is_file(), name)
        for old in (".py", "vcs.sh", "vcs.cmd"):
            self.assertNotIn(old, part)

    def test_copy_sources_exist(self):
        """The sources of the cp and copy commands."""
        sources = []
        for line in section().splitlines():
            words = line.split()
            if words[:1] == ["sudo"]:
                words = words[1:]
            if words[:1] in (["cp"], ["copy"]):
                sources += words[1:-1]
        self.assertTrue(sources)
        for src in sources:
            src = src.replace("\\", "/")
            self.assertTrue(list(ROOT.glob(src)), src)
        for name in ("bin/linux64/vcs", "bin/linux64/vcs-server",
                     "bin/win64/vcs.exe"):
            self.assertIn(name, [s.replace("\\", "/")
                                 for s in sources])

    def test_version(self):
        out = subprocess.run(
            [*client(), "version"], capture_output=True,
            text=True, check=True).stdout
        src = (ROOT / "src" / "VCS.MOD").read_text(
            encoding="utf-8")
        ver = re.search(r'Version = "([\d.]+)"', src).group(1)
        self.assertEqual(out.strip(), f"vcs {ver}")


if __name__ == "__main__":
    unittest.main()
