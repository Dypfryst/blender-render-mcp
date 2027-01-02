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

from app import PC_PROTOKOLL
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
        (data / "render").mkdir()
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

    def start_pc_uten_aa_vente(self):
        threading.Thread(target=self.pc.kjor_alltid, daemon=True).start()

    def start_pc(self):
        self.start_pc_uten_aa_vente()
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
    s = o.ferdig(o.tj.send_render(SCENE)["jobb_id"])
    assert s["tilstand"] == "ferdig" and s["maskin"] == "server"


@pytest.mark.parametrize("klokke, valg, ventet", [("20:00", None, "server"), ("20:00", "ledig", "pc"), ("12:00", "hold_fri", "server"),
                                                  ("20:00", "vanlig", "server")])
def test_spilletid_og_beskjed(o, klokke, valg, ventet):
    o.forskyv = kl(klokke) - time.time()
    if valg:
        o.tj.pc_bruk(valg, 4)
    o.start_pc()
    o.renderer.start()
    assert o.ferdig(o.tj.send_render(SCENE)["jobb_id"])["maskin"] == ventet


def test_beskjeden_gaar_ut_og_overlever_omstart(o):
    h = o.tj.hjelper
    o.tj.pc_bruk("hold_fri", 4)
    ny = Hjelper(o.cfg, o.ko, lambda: "", lambda j: None, lambda: None, klokke=h.klokke)
    assert not ny.aapen() and ny.helse()["beskjed"].startswith("hold_fri til")
    o.forskyv += 4 * 3600 + 1
    assert ny.aapen() and "beskjed" not in ny.helse()


def test_hold_fri_flytter_jobben_som_gaar(o, monkeypatch):
    monkeypatch.setenv("FALSK_BLENDER", "treg")
    o.start_pc()
    jid = o.tj.send_render(SCENE)["jobb_id"]
    o.vent(lambda: o.tj.status(jid)["tilstand"] == "kjører")
    o.tj.pc_bruk("hold_fri", 2)
    o.renderer.start()
    s = o.ferdig(jid)
    assert s["tilstand"] == "ferdig" and s["maskin"] == "server"


def test_pc_startes_paa_nytt_midt_i_en_jobb(o):
    """PC-en får jobben igjen med en gang, og ingen venter på at den gamle skal gå ut."""
    jid = o.tj.send_render(SCENE)["jobb_id"]
    versjon = o.tj.blender_versjon
    for _ in range(2):
        assert o.tj.hjelper.hent(PC_PROTOKOLL, versjon)["jobb"]["jobb_id"] == jid


def test_pc_kan_ta_neste_mens_serveren_lager_video(o):
    a, b = (o.tj.send_render(SCENE)["jobb_id"] for _ in range(2))
    versjon, slipp = o.tj.blender_versjon, threading.Event()
    o.tj.hjelper.avslutt = lambda jobb: slipp.wait(10)
    assert o.tj.hjelper.hent(PC_PROTOKOLL, versjon)["jobb"]["jobb_id"] == a
    mappe = o.ko.hent(a)["mappe"]
    for nr in range(1, 5):
        open(f"{mappe}/bilder/bilde_{nr:04d}.png", "wb").close()
    o.tj.hjelper.ferdig(a, True, "")
    assert o.tj.hjelper.hent(PC_PROTOKOLL, versjon)["jobb"]["jobb_id"] == b
    o.forskyv += TAPT_SEK + 5
    o.tj.hjelper.puls(b, 1, None)
    o.tj.hjelper.rydd()
    assert o.ko.hent(a)["tilstand"] == "kjører"  # den som avsluttes, tas ikke fra PC-en
    slipp.set()


def test_pc_henter_ikke_uten_nettverksstasjonen(o, tmp_path):
    o.pc.data = str(tmp_path / "finnes-ikke")
    threading.Thread(target=o.pc.kjor_alltid, daemon=True).start()
    o.renderer.start()
    s = o.ferdig(o.tj.send_render(SCENE)["jobb_id"])
    assert s["maskin"] == "server" and s["advarsler"] == []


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
    svar = o.tj.hjelper.hent(0, "x")
    assert svar["jobb"] is None and "Oppdater" in svar["melding"]
    jid = o.tj.send_render(SCENE)["jobb_id"]
    assert o.tj.hjelper.hent(PC_PROTOKOLL, o.tj.blender_versjon)["jobb"]["jobb_id"] == jid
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


def test_for_stor_scene_for_serveren_gaar_til_pc(o, monkeypatch):
    """PC-en er på, men opptatt. Serveren går tom for minne og skal ikke prøve om igjen, men vente på PC-en."""
    monkeypatch.setenv("FALSK_BLENDER", "minnefeil_server")
    o.tj.hjelper.hent(PC_PROTOKOLL, o.tj.blender_versjon)
    o.forskyv += 20  # PC-en spurte for 20 sekunder siden, så serveren tar jobben
    jid = o.tj.send_render(SCENE)["jobb_id"]
    o.renderer.start()
    o.vent(lambda: o.ko.hent(jid)["info"].get("trenger_pc"))
    o.start_pc_uten_aa_vente()
    s = o.ferdig(jid)
    assert s["tilstand"] == "ferdig" and s["maskin"] == "pc", s
    assert s["advarsler"] == ["Scenen fikk ikke plass i grafikkminnet på serveren, så PC-en tar den."]


def test_for_stor_scene_naar_pc_slaas_av(o, monkeypatch):
    """Jobben blir ikke stående og vente på en PC som er borte."""
    monkeypatch.setenv("FALSK_BLENDER", "minnefeil_server")
    monkeypatch.setattr("app.renderer.time.sleep", lambda s: None)
    o.tj.hjelper.hent(PC_PROTOKOLL, o.tj.blender_versjon)
    o.forskyv += 20
    jid = o.tj.send_render(SCENE)["jobb_id"]
    o.renderer.start()
    o.vent(lambda: o.ko.hent(jid)["info"].get("trenger_pc"))
    o.forskyv += TAPT_SEK + 5
    s = o.ferdig(jid)
    assert s["tilstand"] == "feilet" and "Grafikkminnet tok slutt" in s["feilmelding"]


def test_ufullstendig_paa_pc_gaar_til_serveren_uten_pause(o, monkeypatch):
    monkeypatch.setenv("FALSK_BLENDER", "mangler_pc")
    o.start_pc()
    o.renderer.start()
    s = o.ferdig(o.tj.send_render(SCENE)["jobb_id"])
    assert s["tilstand"] == "ferdig" and s["maskin"] == "server" and "eik.blend" in s["advarsler"][0], s
    monkeypatch.delenv("FALSK_BLENDER")
    o.vent(lambda: o.tj.hjelper.helse()["tilstand"] == "ledig")
    assert o.ferdig(o.tj.send_render(SCENE)["jobb_id"])["maskin"] == "pc"  # neste scene går på PC-en


def test_gammel_hjelper_faar_ikke_jobber(o):
    """PC-en som ikke er oppdatert, mangler sperren mot ufullstendige bilder."""
    svar = o.tj.hjelper.hent(1, o.tj.blender_versjon)
    assert svar["jobb"] is None and "Oppdater PC-en" in o.tj.helse()["pc"]["advarsel"]


def test_advarer_naar_samme_prosjekt_bygges(o):
    o.tj.bygger.ko.ny_jobb("hus", "x", {"prosjekt": f"{o.cfg.prosjekter_dir}/test"}, "normal", o.cfg.bygg_dir)
    o.tj.bygger.ko.ny_jobb("annet", "x", {"prosjekt": f"{o.cfg.prosjekter_dir}/te"}, "normal", o.cfg.bygg_dir)
    svar = o.tj.send_render(SCENE)
    assert len(svar["advarsler"]) == 1 and "ikke ferdige: hus." in svar["advarsler"][0], svar


def test_tunge_scener_gaar_paa_serveren_naar_den_er_ledig(o, monkeypatch):
    monkeypatch.setenv("FALSK_BLENDER", "treg")
    with open(f"{o.cfg.prosjekter_dir}/test/tung.blend", "w") as f:
        f.write("TUNG")
    tung = SCENE.replace("scene", "tung")
    o.start_pc()
    o.renderer.start()
    a = o.tj.send_render(tung)["jobb_id"]
    o.vent(lambda: o.tj.status(a)["tilstand"] == "kjører")
    assert o.tj.status(a)["maskin"] == "server"
    b = o.tj.send_render(tung)["jobb_id"]  # serveren er opptatt, så PC-en hjelper
    assert o.ferdig(b)["maskin"] == "pc" and o.ferdig(a)["maskin"] == "server"


def test_tung_scene_uten_pc_og_i_spilletiden(o):
    with open(f"{o.cfg.prosjekter_dir}/test/tung.blend", "w") as f:
        f.write("TUNG")
    o.forskyv = kl("20:00") - time.time()
    o.start_pc()
    o.renderer.start()
    assert o.ferdig(o.tj.send_render(SCENE.replace("scene", "tung"))["jobb_id"])["maskin"] == "server"
