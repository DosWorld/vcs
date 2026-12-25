"""
MANUAL.md section 2 (installation, task 100) names
only files that exist; 'vcs version' prints VERSION.
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Install(unittest.TestCase):
    def test_named_files_exist(self):
        text = (ROOT / "MANUAL.md").read_text(encoding="utf-8")
        part = text[text.index("## 2. Installation"):
                    text.index("## 3.")]
        names = set(re.findall(
            r"`([\w.-]+\.(?:py|sh|cmd|md))`", part))
        self.assertIn("vcs-cli.py", names)
        for name in names:
            self.assertTrue((ROOT / name).is_file(), name)
        copied = [a for ln in part.splitlines()
                  for cmd in ln.split("&&")
                  if cmd.split()[:1] in (["cp"], ["sudo"])
                  for a in cmd.split()[1:-1]
                  if a not in ("cp", "-r")]
        self.assertTrue(copied)
        for src in copied:  # sources of the cp commands
            self.assertTrue(list(ROOT.glob(src)), src)

    def test_version(self):
        out = subprocess.run(
            [sys.executable, str(ROOT / "vcs-cli.py"),
             "version"], capture_output=True, text=True,
            check=True).stdout
        src = (ROOT / "vcs-cli.py").read_text(encoding="utf-8")
        ver = re.search(r'VERSION = "([\d.]+)"', src).group(1)
        self.assertEqual(out.strip(), f"vcs {ver}")


if __name__ == "__main__":
    unittest.main()
