"""Bygging gjennom byggecontaineren: filutvekslingen, uten Landlock slik det er på Unraid.
Selve containeren prøves av containerprove.py i GitHub Actions."""

import json
import os
import sys
import threading
import time

import pytest

from app import bytte, sperre
from app import bygg as byggmodul
from app.byggcontainer import Bygger
from app.config import Config
from app.ko import Ko
from app.renderer import Renderprosess
from app.tjeneste import Avvist, Tjeneste

FALSK = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "falsk_blender.py")]
pytestmark = pytest.mark.skipif(os.name != "posix", reason="bare Linux")


@pytest.fixture
def oppsett(tmp_path, monkeypatch):
    monkeypatch.setattr(sperre, "abi", lambda: 0)
    data = tmp_path / "data"
    (data / "prosjekter" / "hus").mkdir(parents=True)
    (tmp_path / "hemmelig.txt").write_text("hemmelig")
    cfg = Config(mcp_token="x" * 32, data_dir=data.as_posix(), config_dir=(tmp_path / "config").as_posix(), min_free_gb=0)
    ko = Ko(cfg.ko_db)
    tj = Tjeneste(cfg, ko, Renderprosess(cfg, ko, blender=FALSK, nvidia=False), blender=FALSK)
    tj.bygger.start()
    cfg2 = Config(data_dir=cfg.data_dir, config_dir="/finnes-ikke", bytte_dir=f"{cfg.config_dir}/bygg")
    container = Bygger(cfg2, blender=FALSK)
    yield cfg, tj, container, tmp_path
    container.stopp_alt.set()
    tj.bygger.stopp()


def start(container, tj):
    threading.Thread(target=container.kjor_alltid, daemon=True).start()
    frist = time.time() + 5
    while not tj.helse()["bygg"]["klar"] and time.time() < frist:
        time.sleep(0.05)


def kjor(tj, skript, **kw):
    s = tj.bygg(**{"prosjekt": "hus", "skript": skript, "vent_sekunder": 20, **kw})
    assert s["tilstand"] in ("ferdig", "feilet"), s
    return s


def test_uten_container_er_bygging_av(oppsett):
    _, tj, container, _ = oppsett
    assert tj.helse()["bygg"]["klar"] is False
    with pytest.raises(Avvist, match="blender-bygg"):
        tj.bygg(prosjekt="hus", skript="pass")


def test_hele_veien(oppsett):
    cfg, tj, container, tmp = oppsett
    start(container, tj)
    h = tj.helse()["bygg"]
    assert h["klar"] and "egen container" in h["laas"] and "advarsel" not in h
    s = kjor(tj, "import sys\nfrom byggmiljo import UT\nopen('vegg.txt','w').write('æ')\nopen(UT+'/a.txt','w').write('b')\n"
                 "print('hei')\nresultat = {'arg': sys.argv[1:]}", skript_fil="skript/v.py", argumenter=["x y"])
    assert s["tilstand"] == "ferdig" and s["resultat"] == {"arg": ["x y"]} and "hei" in s["siste_loggrader"], s
    assert s["endrede_filer"]["antall"] == 2
    assert (tmp / "data/prosjekter/hus/skript/v.py").exists()
    assert open(s["jobbmappe"]["linux"] + "/ut/a.txt").read() == "b"
    assert kjor(tj, "", skript_fil="skript/v.py", argumenter=["2"])["resultat"] == {"arg": ["2"]}
    s = kjor(tj, "x = 1\nx.nei()")
    assert "AttributeError" in s["feilmelding"] and "linje 2" in s["feilmelding"]
    assert os.listdir(cfg.bytte_inn) == [] and os.listdir(cfg.bytte_ut) == [bytte.PULS]


def test_avbryt_og_tidsgrense(oppsett):
    _, tj, container, tmp = oppsett
    start(container, tj)
    jid = tj.bygg(prosjekt="hus", skript="import time\nprint('i gang', flush=True)\ntime.sleep(3)\nopen('for sent','w')\ntime.sleep(60)")["jobb_id"]
    frist = time.time() + 10
    while "i gang" not in tj.status(jid).get("siste_loggrader", []) and time.time() < frist:
        time.sleep(0.2)
    assert "i gang" in tj.status(jid)["siste_loggrader"]  # loggen vises underveis
    assert tj.avbryt(jid)["tilstand"] == "avbrutt"
    s = kjor(tj, "import time; time.sleep(60)", maks_minutter=0.02)
    assert "ble stoppet" in s["feilmelding"], s


def test_containeren_stopper_midt_i_jobben(oppsett, monkeypatch):
    cfg, tj, container, _ = oppsett
    monkeypatch.setattr(byggmodul, "PULS_SEK", 1)
    bytte.skriv_json(f"{cfg.bytte_ut}/{bytte.PULS}", {"tid": time.time(), "versjon": "0"})
    assert "advarsel" in tj.helse()["bygg"]
    s = kjor(tj, "pass")
    assert "svarer ikke" in s["feilmelding"], s


def test_omstart_kjorer_ikke_om_igjen(oppsett):
    cfg, tj, container, tmp = oppsett
    bytte.skriv_json(f"{cfg.bytte_inn}/bygg-1.json", {"kode": "open('igjen','w')"})
    os.makedirs(f"{cfg.bytte_ut}/bygg-1")
    start(container, tj)
    time.sleep(0.5)
    assert "startet på nytt" in bytte.les_json(cfg.bytte_ut, "bygg-1", "svar.json")["feil"]
    assert not (tmp / "data/prosjekter/hus/igjen").exists()


@pytest.mark.parametrize("skript", [
    "os.symlink(H, UT + '/a.png'); os.symlink(H, UT + '/resultat.json')",
    "os.rmdir(UT); os.symlink(os.path.dirname(H), UT)",
    "os.remove(J + '/logg.txt'); os.symlink(H, J + '/logg.txt')",
    "os.mkfifo(UT + '/a.png')",
])
def test_lenker_fra_skriptet_folges_ikke(oppsett, skript):
    cfg, tj, container, tmp = oppsett
    start(container, tj)
    s = kjor(tj, f"import os\nfrom byggmiljo import UT\nJ = os.path.dirname(UT)\nH = {str(tmp / 'hemmelig.txt')!r}\n{skript}")
    svar, bilder = tj.resultat(s["jobb_id"])
    assert bilder == [] and "hemmelig" not in json.dumps(svar.get("resultat")) + "".join(svar["siste_loggrader"])
    for rot, _, navn in os.walk(s["jobbmappe"]["linux"]):
        for n in navn:
            assert not os.path.islink(f"{rot}/{n}") and b"hemmelig\n" not in open(f"{rot}/{n}", "rb").read().splitlines()
            assert open(f"{rot}/{n}", "rb").read() != b"hemmelig"
    assert (tmp / "hemmelig.txt").read_text() == "hemmelig"
