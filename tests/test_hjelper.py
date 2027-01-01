"""PC-en som hjelper, hele veien over HTTP: ekte server, ekte hjelper og falsk Blender."""

import json
import os
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn

from app.config import Config
from app.hjelper import TAPT_SEK, Hjelper, les_tidsrom
from app.ko import Ko
from app.renderer import Renderprosess
from app.server import lag_app
from app.tjeneste import Tjeneste
from pc.hjelper import Hjelper as Pc

FALSK = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "falsk_blender.py")]
SCENE = r"B:\prosjekter\test\scene.blend"


def kl(tekst):
    return time.mktime(time.strptime(f"2027-01-04 {tekst}", "%Y-%m-%d %H:%M"))


class Oppsett:
    def __init__(self, tmp_path):
        data = tmp_path / "data"
        (data / "prosjekter" / "test").mkdir(parents=True)
        (data / "prosjekter" / "test" / "scene.blend").write_text("scene")
        self.cfg = Config(mcp_token="m" * 32, pc_token="p" * 32, data_dir=data.as_posix(),
                          config_dir=(tmp_path / "config").as_posix(), min_free_gb=0)
        self.ko = Ko(self.cfg.ko_db)
        self.renderer = Renderprosess(self.cfg, self.ko, blender=FALSK, nvidia=False)
        self.tj = Tjeneste(self.cfg, self.ko, self.renderer, blender=FALSK)
        self.forskyv = kl("12:00") - time.time()
        self.tj.hjelper.klokke = lambda: time.time() + self.forskyv
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(lag_app(self.cfg, self.tj), host="127.0.0.1", port=self.port, log_level="error"))
        threading.Thread(target=self.server.run, daemon=True).start()
        while not self.server.started:
            time.sleep(0.02)
        self.pc = Pc({"url": f"http://127.0.0.1:{self.port}", "token": "p" * 32, "data": data.as_posix(), "blender": ""}, blender=FALSK)

    def start_pc(self):
        threading.Thread(target=self.pc.kjor_alltid, daemon=True).start()
        self.vent(lambda: self.tj.hjelper.helse()["tilstand"] == "ledig")

    def vent(self, sjekk, sek=20):
        frist = time.time() + sek
        while not sjekk() and time.time() < frist:
            time.sleep(0.05)
        assert sjekk()

    def ferdig(self, jid):
        self.vent(lambda: self.tj.status(jid)["tilstand"] in ("ferdig", "feilet"))
        return self.tj.status(jid)


@pytest.fixture
def o(tmp_path, monkeypatch):
    monkeypatch.delenv("FALSK_BLENDER", raising=False)
    monkeypatch.setattr("pc.hjelper.VENT", 0.1)
    monkeypatch.setattr("pc.hjelper.PULS", 0.1)
    o = Oppsett(tmp_path)
    yield o
    o.pc.stopp.set()
    o.renderer.stopp()
    o.server.should_exit = True


def test_tidsrom(o):
    h = o.tj.hjelper
    for stengt, tid, aapen in (("19:00-23:00", "18:59", True), ("19:00-23:00", "19:00", False), ("19:00-23:00", "22:59", False),
                               ("19:00-23:00", "23:00", True), ("22:00-02:00", "01:00", False), ("22:00-02:00", "12:00", True), ("", "20:00", True)):
        h.stengt, h.klokke = les_tidsrom(stengt), lambda t=tid: kl(t)
        assert h.aapen() is aapen, (stengt, tid)
    with pytest.raises(ValueError, match="19:00-23:00"):
        les_tidsrom("kveld")


def test_pc_tar_jobben_naar_den_er_ledig(o):
    o.start_pc()
    o.renderer.start()
    s = o.ferdig(o.tj.send_render(SCENE)["jobb_id"])
    assert s["tilstand"] == "ferdig" and s["maskin"] == "pc" and s["bilde"] == "4 av 4", s
    mappe = s["jobbmappe"]["linux"]
    assert sorted(os.listdir(f"{mappe}/bilder")) == [f"bilde_{n:04d}.png" for n in range(1, 5)]
    assert "rendret på PC-en" in open(f"{mappe}/logg.txt", encoding="utf-8").read()


def test_begge_arbeider_samtidig(o, monkeypatch):
    monkeypatch.setenv("FALSK_BLENDER", "treg")
    o.start_pc()
    o.renderer.start()
    a, b = (o.tj.send_render(SCENE)["jobb_id"] for _ in range(2))
    o.vent(lambda: {j["maskin"] for j in o.ko.aktive()} == {"pc", "server"})
    assert {o.ferdig(a)["maskin"], o.ferdig(b)["maskin"]} == {"pc", "server"}


def test_uten_pc_tar_serveren_alt(o):
    o.renderer.start()
    s = o.ferdig(o.tj.send_render(SCENE, maskin="pc")["jobb_id"])
    assert s["tilstand"] == "ferdig" and s["maskin"] == "server"


@pytest.mark.parametrize("klokke, maskin, ventet", [("20:00", "auto", "server"), ("20:00", "pc", "pc"), ("12:00", "server", "server")])
def test_spilletid_og_beskjed(o, klokke, maskin, ventet):
    o.forskyv = kl(klokke) - time.time()
    o.start_pc()
    o.renderer.start()
    assert o.ferdig(o.tj.send_render(SCENE, maskin=maskin)["jobb_id"])["maskin"] == ventet


def test_spilletiden_starter_midt_i_en_jobb(o, monkeypatch):
    monkeypatch.setenv("FALSK_BLENDER", "treg")
    o.start_pc()
    jid = o.tj.send_render(SCENE)["jobb_id"]
    o.vent(lambda: o.tj.status(jid)["bilde"].startswith(("1", "2")))
    o.forskyv = kl("19:00") - time.time()
    o.vent(lambda: o.tj.status(jid)["tilstand"] == "venter")
    forste = o.tj.status(jid)["jobbmappe"]["linux"] + "/bilder/bilde_0001.png"
    laget = os.stat(forste).st_mtime_ns
    o.renderer.start()
    s = o.ferdig(jid)
    assert s["tilstand"] == "ferdig" and s["maskin"] == "server"
    assert os.stat(forste).st_mtime_ns == laget  # ferdige bilder lages ikke på nytt


def test_pc_slaas_av_midt_i_en_jobb(o, monkeypatch):
    monkeypatch.setenv("FALSK_BLENDER", "henger")
    svar = o.tj.hjelper.hent("0", "x")
    assert svar["jobb"] is None and "Oppdater" in svar["melding"]
    jid = o.tj.send_render(SCENE)["jobb_id"]
    from app import __version__
    assert o.tj.hjelper.hent(__version__, o.tj.blender_versjon)["jobb"]["jobb_id"] == jid
    o.tj.hjelper.rydd()
    assert o.tj.status(jid)["tilstand"] == "kjører"
    o.forskyv += TAPT_SEK + 5
    o.tj.hjelper.rydd()
    assert o.tj.status(jid)["tilstand"] == "venter"
    assert o.tj.hjelper.puls(jid, 1, None)["fortsett"] is False
    monkeypatch.delenv("FALSK_BLENDER")
    o.renderer.start()
    assert o.ferdig(jid)["maskin"] == "server"


def test_feil_paa_pc_gaar_til_serveren(o):
    o.pc.blender = [sys.executable, "-c", "import sys; print('Blender 5.3.1 (falsk)') if '--version' in sys.argv else sys.exit(3)"]
    o.start_pc()
    o.renderer.start()
    s = o.ferdig(o.tj.send_render(SCENE)["jobb_id"])
    assert s["tilstand"] == "ferdig" and s["maskin"] == "server" and "Feilet på PC-en" in s["advarsler"][0], s


def test_avbryt_paa_pc(o, monkeypatch):
    monkeypatch.setenv("FALSK_BLENDER", "henger")
    o.start_pc()
    jid = o.tj.send_render(SCENE)["jobb_id"]
    o.vent(lambda: o.tj.status(jid)["tilstand"] == "kjører")
    assert "PC-en stopper" in o.tj.avbryt(jid)["melding"]
    o.vent(lambda: o.tj.hjelper.helse()["tilstand"] == "ledig")  # hjelperen er klar for neste


def test_omstart_av_serveren_beholder_jobben_paa_pc(o):
    jid = o.tj.send_render(SCENE)["jobb_id"]
    o.ko.neste(maskin="pc")
    assert Ko(o.cfg.ko_db).gjenopprett_etter_omstart() == []
    ny = Hjelper(o.cfg, o.ko, lambda: "", lambda j: None, lambda: None, klokke=lambda: kl("12:00"))
    ny.rydd()
    assert ny.puls(jid, 1, None) == {"fortsett": True}


def test_nokler_holdes_adskilt(o):
    def kode(sti, nokkel):
        req = urllib.request.Request(f"http://127.0.0.1:{o.port}{sti}", b"{}", {"Authorization": f"Bearer {nokkel}"})
        try:
            return urllib.request.urlopen(req, timeout=5).status
        except urllib.error.HTTPError as feil:
            return feil.code
    assert kode("/pc/hent", "m" * 32) == 401 and kode("/pc/hent", "") == 401
    assert kode("/mcp", "p" * 32) == 401
    assert kode("/pc/hent", "p" * 32) == 400 and kode("/pc/annet", "p" * 32) == 404


def test_gammel_ko_oppgraderes(tmp_path):
    db = str(tmp_path / "ko.db")
    Ko(db).ny_jobb("a", "x", {}, "normal", "/r")
    k = sqlite3.connect(db)
    k.execute("ALTER TABLE jobber DROP COLUMN maskin")
    k.commit()
    k.close()
    ko = Ko(db)
    assert ko.aktive()[0]["maskin"] == "server"
