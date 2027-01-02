"""Delen som kjører på PC-en, mot en liten falsk server. Kjøres også på Windows i GitHub Actions."""

import http.server
import json
import os
import sys
import threading
import time

from app import PC_PROTOKOLL
from pc import hjelper

FALSK = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "falsk_blender.py")]
JID = "2027-01-01_0001_test"


def kjor(tmp_path, monkeypatch, modus, fortsett=lambda antall: True):
    monkeypatch.setenv("FALSK_BLENDER", modus)
    monkeypatch.setattr(hjelper, "PULS", 0.1)
    monkeypatch.setattr(hjelper, "VENT", 0.1)
    mappe = tmp_path / "data" / "render" / JID
    (mappe / "kilde").mkdir(parents=True)
    (mappe / "bilder").mkdir()
    (mappe / "kilde" / "scene.blend").write_text("scene")
    (mappe / "bilder" / "bilde_0001.png").write_bytes(b"gammelt")
    kall = []

    class Server(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            kall.append((self.path, d, self.headers["Authorization"]))
            hentet = sum(p == "/pc/hent" for p, *_ in kall)
            svar = {"/pc/hent": {"jobb": {"jobb_id": JID, "format": "PNG", "bilder": [1, 2, 3, 4], "ferdige": [1],
                                          "maks_bildeminutter": 1,
                                          "stier": {"data_dir": "/data", "win_prefix": "B:\\", "unc_prefix": ""}} if hentet == 1 else None},
                    "/pc/puls": {"fortsett": fortsett(sum(p == "/pc/puls" for p, *_ in kall))}}.get(self.path, {})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(svar).encode())

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    h = hjelper.Hjelper({"url": f"http://127.0.0.1:{server.server_port}", "token": "hemmelig", "data": str(tmp_path / "data"), "blender": ""},
                        blender=FALSK)
    threading.Thread(target=h.kjor_alltid, daemon=True).start()
    frist = time.time() + 30
    while sum(p == "/pc/hent" for p, *_ in kall) < 2 and time.time() < frist:
        time.sleep(0.05)
    h.stopp.set()
    server.shutdown()
    return kall, mappe / "bilder"


def test_rendrer_og_melder_fra(tmp_path, monkeypatch):
    kall, bilder = kjor(tmp_path, monkeypatch, "")
    assert kall[0] == ("/pc/hent", {"protokoll": PC_PROTOKOLL, "blender": "Blender 5.3.1 (falsk)"}, "Bearer hemmelig")
    assert [d for p, d, _ in kall if p == "/pc/ferdig"] == [{"jobb_id": JID, "ok": True, "feil": ""}]
    assert (bilder / "bilde_0001.png").read_bytes() == b"gammelt"
    assert sorted(f.name for f in bilder.iterdir()) == [f"bilde_{n:04d}.png" for n in range(1, 5)]


def test_stopper_naar_serveren_sier_stopp(tmp_path, monkeypatch):
    start = time.time()
    kall, bilder = kjor(tmp_path, monkeypatch, "henger", lambda antall: antall < 5)
    assert time.time() - start < 25  # falsk Blender henger i 60 s, så den er stoppet
    assert not [p for p, *_ in kall if p == "/pc/ferdig"]
    assert [f.name for f in bilder.iterdir()] == ["bilde_0001.png"]
