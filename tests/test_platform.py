"""Checks for the code that differs between Linux, macOS and Windows."""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from cppgraph import keystore, system, termio  # noqa: E402
from cppgraph.project import _split_windows, split_command  # noqa: E402


class WindowsKeys(unittest.TestCase):
    def key(self, ch="\x00", vk=0, down=True, rep=1, state=0):
        _K, R = termio._win_structs()
        r = R()
        r.EventType = 1
        k = r.Event.KeyEvent
        k.bKeyDown, k.UnicodeChar, k.wVirtualKeyCode, k.wRepeatCount, k.dwControlKeyState = down, ch, vk, rep, state
        return r

    def test_keys_become_vt_text(self):
        _K, R = termio._win_structs()
        resize = R()
        resize.EventType = 4
        recs = [self.key("a"), self.key("a", down=False), self.key(vk=0x26), self.key(vk=0x09, state=0x10),
                self.key("\ud83d"), self.key("\ude00"), self.key("x", rep=3), resize]
        text, resized = termio.records_to_text(recs)
        self.assertEqual(text, "a\x1b[A\x1b[Z😀xxx")
        self.assertTrue(resized)

    def test_vt_input_passes_through(self):
        recs = [self.key(c) for c in "\x1b[<0;5;3M"]
        self.assertEqual(termio.records_to_text(recs), ("\x1b[<0;5;3M", False))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_input_record_layout(self):
        _K, R = termio._win_structs()
        self.assertEqual(ctypes.sizeof(R), 20)


class CompileCommands(unittest.TestCase):
    def test_msvc(self):
        cmd = r'C:\VS\bin\cl.exe /nologo /IC:\p\include -I"C:\my dir\inc" /external:IC:\vcpkg\include /DX=\"a\" /c C:\p\a.cpp'
        self.assertEqual(split_command(cmd), [r"C:\VS\bin\cl.exe", "/nologo", r"/IC:\p\include", r"-IC:\my dir\inc",
                                              r"/external:IC:\vcpkg\include", '/DX="a"', "/c", r"C:\p\a.cpp"])

    def test_quoted_program(self):
        self.assertEqual(_split_windows(r'"C:\Program Files\LLVM\bin\clang++.exe" -IC:\a -c x.cpp'),
                         [r"C:\Program Files\LLVM\bin\clang++.exe", r"-IC:\a", "-c", "x.cpp"])

    @unittest.skipIf(sys.platform == "win32", "POSIX shell quoting")
    def test_posix(self):
        self.assertEqual(split_command('/usr/bin/c++ -I/x "-DX=1 2" -c a.cpp'), ["/usr/bin/c++", "-I/x", "-DX=1 2", "-c", "a.cpp"])


class System(unittest.TestCase):
    def test_pid_alive(self):
        self.assertTrue(system.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(system.pid_alive(p.pid))
        self.assertFalse(system.pid_alive(0))

    def test_config_dirs_are_absolute(self):
        self.assertTrue(os.path.isabs(system.CONFIG_DIR))
        self.assertTrue(os.path.isabs(system.CACHE_DIR))

    def test_run_argv_runs(self):
        r = subprocess.run(system.run_argv() + ["--version"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cppgraph", r.stdout + r.stderr)

    def test_editor_fallback(self):
        argv, name, _p, _t = system.editor_command(os.path.abspath(__file__), 3)
        self.assertTrue(argv is None or isinstance(argv, list))

    def test_replace_file(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            open(a, "w").close()
            open(b, "w").close()
            system.replace_file(a, b)
            self.assertFalse(os.path.exists(a))


@unittest.skipUnless(os.environ.get("CI"), "writes to the real password store; CI only")
class Keystore(unittest.TestCase):
    def test_round_trip(self):
        if not keystore.available():
            self.skipTest("no password store")
        secret = "sk-ant-test-" + "x" * 30
        if not keystore.set(secret):
            if sys.platform == "win32":
                self.fail("Credential Manager refused the test secret")
            self.skipTest("password store not usable here")
        try:
            self.assertEqual(keystore.get(), secret)
        finally:
            keystore.delete()
        self.assertIsNone(keystore.get())


class EndToEnd(unittest.TestCase):
    """Scan a small project and serve it, the way the app does."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.tmp.name
        files = {"CMakeLists.txt": "project(t CXX)\nadd_executable(app main.cpp Shape.h)\n",
                 "main.cpp": '#include "Shape.h"\nint main() { Circle c; }\n',
                 "Shape.h": "#pragma once\nstruct Shape { virtual ~Shape() = default; };\nstruct Circle : Shape {};\n"}
        for rel, text in files.items():
            with open(os.path.join(root, rel), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
        cls.root = root

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_cli(self, *args):
        env = dict(os.environ, NO_COLOR="1", PYTHONIOENCODING="utf-8")
        return subprocess.run(system.run_argv() + list(args), capture_output=True, text=True, encoding="utf-8",
                              timeout=120, env=env)

    def test_json(self):
        r = self.run_cli("json", self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        text = json.dumps(data)
        self.assertIn("Circle", text)
        self.assertIn("Shape.h", text)
        for root in {self.root, os.path.realpath(self.root)}:
            text = text.replace(json.dumps(root)[1:-1], "ROOT")
        self.assertNotIn("\\\\", text)  # project paths use forward slashes on every OS

    def test_print(self):
        r = self.run_cli("print", self.root, "--view", "types", "--color", "never")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Circle", r.stdout)

    def test_server(self):
        from cppgraph.project import Project
        from cppgraph.server import make_server

        project = Project(self.root)
        project.refresh()
        httpd, url = make_server(project)
        t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(url + "api/meta", timeout=10) as r:
                meta = json.load(r)
            self.assertEqual(meta["summary"]["stats"]["types"] >= 2, True)
            with urllib.request.urlopen(url, timeout=10) as r:
                self.assertIn(b"<html", r.read().lower())
        finally:
            httpd.stopping = True
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
