"""Run the test suite against a server binary (the client
is that of bin/, or VCS_BIN if set) and report the
outcome of every test. Exit 0 unless the run itself crashed.
Usage: python tools/STEST.PY [--bin PATH] [--list-failed]
                             [test_module]..."""
import PTEST

if __name__ == "__main__":
    PTEST.main("VCS_SRV_BIN", "bin/win64/vcs-server.exe",
               "server")
