"""Paths and tools of the build, named once. OGO and GO may be
overridden by environment variables of the same name."""
import os
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
LIB = SRC / "lib"
BUILD = ROOT / "build"
BIN = ROOT / "bin"

OGO = os.environ.get("OGO") or r"C:\dev\ogo\bin\ogo.exe"
GO = os.environ.get("GO") or r"C:\dev\toolchain\go\bin\go.exe"

# (folder in bin/, GOOS, GOARCH, suffix of a program)
TARGETS = [
    ("win64", "windows", "amd64", ".exe"),
    ("linux64", "linux", "amd64", ""),
    ("macos64", "darwin", "amd64", ""),
]

# (program name, its main module in src/)
PROGRAMS = [("vcs", "VCS.MOD"), ("vcs-server", "VSERVER.MOD"),
            ("vcs-export", "VEXPORT.MOD")]


def go_env():
    """Environment of the Go tools: offline, and everything
    they keep is under build/."""
    env = dict(os.environ)
    for name, folder in (("GOCACHE", "gocache"),
                         ("GOPATH", "gopath"),
                         ("GOTMPDIR", "gotmp"),
                         ("APPDATA", "appdata")):
        env[name] = str(BUILD / folder)
        os.makedirs(env[name], exist_ok=True)
    env.update(GO=GO, GOTOOLCHAIN="local", GOPROXY="off",
               GOFLAGS="-mod=mod", GOENV="off", GOWORK="off",
               CGO_ENABLED="0")
    return env
