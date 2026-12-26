"""Offline #294 test model. Run from the PR checkout with Python 3.9+.
Optional WPM_TEST_EXE points to an official winuxcmd.exe for status reads only.
All model writes are confined to a fresh temporary root. No client update.
"""
import doctest
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context


def load_contract():
    # Run the original examples and reuse their actual decision function.
    os.environ["WPM_BASE"] = os.environ["WPM_CANDIDATE"] = "index.json"
    doc = Path("docs/index-shadow.md")
    test = doctest.DocTestParser().get_doctest(
        doc.read_text(encoding="utf-8"), {}, doc.name, str(doc), 0)
    result = doctest.DocTestRunner().run(test, clear_globs=False)
    if result.failed:
        raise RuntimeError("baseline doctest failed")
    return test.globs["read"], test.globs["decide"]


def replace(path, data):
    stage = path.with_suffix(".stage")
    stage.write_bytes(data)
    stage.replace(path)


def model(active, candidate):
    read, decide = load_contract()
    backup = active.with_suffix(".previous")
    current = read(active)
    old = read(backup)
    usable = decide(old, old)[0] == "candidate"
    if decide(old if usable else current, current)[0] != "candidate":
        if not usable:
            return "stop", []
        replace(active, backup.read_bytes())
        return "restored", []
    if candidate is None:
        return "current", []
    decision, ids = decide(current, read(candidate))
    if decision == "candidate":
        replace(backup, active.read_bytes())
        replace(active, candidate.read_bytes())
    return decision, ids


class CacheShadow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.active = self.root / ".wpm" / "indexes" / "official.json"
        self.active.parent.mkdir(parents=True)
        self.backup = self.active.with_suffix(".previous")
        self.next = self.root / "candidate.json"
        self.original = Path("index.json").read_bytes()
        self.active.write_bytes(self.original)
        self.new = json.loads(self.original)
        self.new["version"] += "-fixture"
        self.next.write_text(json.dumps(self.new), encoding="utf-8")

    def restart(self, candidate=None):
        # No in-memory state survives between decisions.
        with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
            return pool.submit(model, self.active, candidate).result(timeout=30)

    def status(self):
        exe = os.getenv("WPM_TEST_EXE")
        if exe:
            payload = json.loads(subprocess.check_output(
                [exe, "wpm", "--root", str(self.root), "--json", "index", "status"],
                timeout=20))
            expected = json.loads(self.active.read_bytes())
            self.assertEqual(Path(payload["local_index"]).resolve(), self.active)
            self.assertEqual(payload["version"], expected["version"])
            self.assertEqual(payload["packages"], len(expected["packages"]))

    def test_reject_before_and_after_rotation(self):
        valid = self.next.read_bytes()
        self.next.write_bytes(b'{"packages":[]}')
        self.assertEqual(self.restart(self.next), ("retain", ["<index>"]))
        self.assertEqual(self.active.read_bytes(), self.original)
        self.assertFalse(self.backup.exists())
        self.next.write_bytes(valid)
        self.assertEqual(self.restart(self.next), ("candidate", []))
        self.assertEqual(self.active.read_bytes(), valid)
        self.status()
        self.new["packages"] = [p for p in self.new["packages"] if p["name"] != "niugit"]
        self.next.write_text(json.dumps(self.new), encoding="utf-8")
        self.assertEqual(self.restart(self.next), ("retain", ["git", "niugit"]))
        self.assertEqual(self.restart(), ("current", []))
        self.assertEqual(self.active.read_bytes(), valid)
        self.assertEqual(self.backup.read_bytes(), self.original)
        self.status()

    def test_restart_and_restore(self):
        self.assertEqual(self.restart(self.next), ("candidate", []))
        self.active.with_suffix(".stage").write_bytes(b"unfinished")
        self.assertEqual(self.restart(), ("current", []))
        self.assertEqual(self.active.read_bytes(), self.next.read_bytes())
        for damage in ("missing", "incomplete", "empty", "partial"):
            with self.subTest(damage=damage):
                if damage == "missing":
                    self.active.unlink()
                elif damage == "incomplete":
                    self.active.write_bytes(self.original[:40])
                elif damage == "partial":
                    self.active.write_text(json.dumps(dict(self.new, packages=self.new["packages"][:-1])))
                else:
                    self.active.write_text(json.dumps(dict(self.new, packages=[])))
                self.assertEqual(self.restart(), ("restored", []))
                self.assertEqual(self.active.read_bytes(), self.original)
                self.assertEqual(self.backup.read_bytes(), self.original)
                self.assertEqual(self.restart(), ("current", []))
                self.status()

    def test_neither_usable(self):
        self.active.write_bytes(b"")
        self.backup.write_bytes(b"{}")
        self.assertEqual(self.restart(self.next), ("stop", []))
        self.assertEqual(self.active.read_bytes(), b"")
        self.assertEqual(self.backup.read_bytes(), b"{}")


if __name__ == "__main__":
    print("Client status:", os.getenv("WPM_TEST_EXE") or "SKIPPED (model only)", flush=True)
    unittest.main(verbosity=2)
