"""Bygging gjennom byggecontaineren: filutvekslingen, uten Landlock slik det er på Unraid.
Selve containeren prøves av containerprove.py i GitHub Actions."""

import os
import sys
import threading
import time

import pytest

from app import bytte, sperre
from app import bygg as byggmodul
from app.byggcontainer import Bygger, aktive_nett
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
    "os.symlink('/etc', 'ut')",
    "os.symlink('hus', '../annet')",
    "import subprocess; subprocess.run(['ln', '-s', '/etc', 'ut'], check=True)",
    "import ctypes; l = ctypes.CDLL(None, use_errno=True); l.symlink(b'/etc', b'ut') and os.strerror(1/0)",
])
def test_skript_kan_ikke_lage_lenker(oppsett, skript):
    _, tj, container, tmp = oppsett
    start(container, tj)
    s = kjor(tj, "import os\nopen('a', 'w').close(); os.link('a', 'b'); os.rename('b', 'c')\n" + skript)
    assert s["tilstand"] == "feilet", s
    assert sorted(os.listdir(tmp / "data/prosjekter")) == ["hus"]
    assert sorted(os.listdir(tmp / "data/prosjekter/hus")) == ["a", "c"]


def test_lenker_i_ut_folges_ikke(tmp_path):
    """Skulle det likevel finnes lenker, leser render-tjenesten ikke gjennom dem."""
    hemmelig = tmp_path / "hemmelig.txt"
    hemmelig.write_text('{"a": 1}')
    ut = tmp_path / "ut"
    (ut / "j").mkdir(parents=True)
    os.symlink(hemmelig, ut / "j" / "svar.json")
    os.symlink(tmp_path, ut / "k")
    os.mkfifo(ut / "j" / "fifo")
    (ut / "j" / "stor").write_bytes(b"x" * 100)
    assert bytte.les_json(str(ut), "j", "svar.json") is None
    assert bytte.les_trygt(str(ut), "k", "hemmelig.txt", maks=100) is None
    assert bytte.les_trygt(str(ut), "j", "fifo", maks=100) is None
    assert bytte.les_trygt(str(ut), "j", "stor", maks=99) is None
    assert bytte.les_trygt(str(ut), "j", "stor", maks=100) == b"x" * 100
    assert bytte.filnavn(str(ut), "k") == []


def test_diskgrense(oppsett):
    _, tj, container, _ = oppsett
    container.cfg.max_build_ut_gb = 0.01
    start(container, tj)
    s = kjor(tj, "import time\nfrom byggmiljo import UT\nopen(UT + '/x', 'wb').write(b'x' * 30_000_000)\ntime.sleep(30)")
    assert "MAX_BUILD_UT_GB" in s["feilmelding"], s
    container.cfg.max_build_ut_gb, container.cfg.min_free_gb = 20, 10**9
    s = kjor(tj, "import time; time.sleep(30)")
    assert "MIN_FREE_GB" in s["feilmelding"], s


def test_nettsjekk(tmp_path):
    (tmp_path / "bonding_masters").write_text("")  # finnes på Unraid også uten nett
    for navn, flagg in (("lo", "0x9"), ("tunl0", "0x80")):
        (tmp_path / navn).mkdir()
        (tmp_path / navn / "flags").write_text(flagg + "\n")
    assert aktive_nett(str(tmp_path)) == []
    (tmp_path / "eth0").mkdir()
    (tmp_path / "eth0" / "flags").write_text("0x1003\n")
    assert aktive_nett(str(tmp_path)) == ["eth0"]


def vent_paa(sjekk, sek=15):
    frist = time.time() + sek
    while not sjekk() and time.time() < frist:
        time.sleep(0.05)
    assert sjekk()


def test_to_prosjekter_samtidig(oppsett):
    """Jobbene venter på hverandre, så begge blir bare ferdige hvis de går samtidig."""
    _, tj, container, tmp = oppsett
    (tmp / "data/prosjekter/bil").mkdir()
    start(container, tj)
    assert tj.helse()["bygg"]["samtidig"] == 2
    kode = ("import os, time\nopen('her','w').close()\nfrist = time.time() + 15\n"
            "while not os.path.exists('../{}/her'):\n    assert time.time() < frist\n    time.sleep(.05)")
    a = tj.bygg(prosjekt="hus", skript=kode.format("bil"))["jobb_id"]
    b = tj.bygg(prosjekt="bil", skript=kode.format("hus"))["jobb_id"]
    vent_paa(lambda: tj.status(a)["tilstand"] == tj.status(b)["tilstand"] == "ferdig")


def test_samme_prosjekt_etter_hverandre(oppsett):
    _, tj, container, tmp = oppsett
    start(container, tj)
    kode = "import os, time\nassert not os.path.exists('laas')\nopen('laas','w').close()\ntime.sleep(.5)\nos.remove('laas')"
    jobber = [tj.bygg(prosjekt="hus", skript=kode)["jobb_id"] for _ in range(3)]
    vent_paa(lambda: all(tj.status(j)["tilstand"] == "ferdig" for j in jobber))


def test_en_jobb_stopper_ikke_den_andre(oppsett):
    """Avbrudd og opprydding gjelder bare egen jobb, også prosesser den har sluppet løs."""
    _, tj, container, tmp = oppsett
    (tmp / "data/prosjekter/bil").mkdir()
    start(container, tj)
    lang = tj.bygg(prosjekt="hus", skript="import time\nopen('i gang','w').close()\ntime.sleep(4)\nresultat = 1")["jobb_id"]
    vent_paa((tmp / "data/prosjekter/hus/i gang").exists)
    kort = tj.bygg(prosjekt="bil", vent_sekunder=10, skript="import subprocess\n"
                   "resultat = subprocess.Popen(['sleep', '300'], start_new_session=True).pid")
    assert kort["tilstand"] == "ferdig", kort
    vent_paa(lambda: not _lever(kort["resultat"]))
    henger = tj.bygg(prosjekt="bil", skript="import time; time.sleep(60)")["jobb_id"]
    vent_paa(lambda: tj.status(henger)["tilstand"] == "kjører")
    assert tj.avbryt(henger)["tilstand"] == "avbrutt"
    assert tj.status(lang)["tilstand"] == "kjører"
    vent_paa(lambda: tj.status(lang)["tilstand"] == "ferdig")
    assert tj.status(lang)["resultat"] == 1


def _lever(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_samlet_minne_stopper_den_nyeste(oppsett):
    _, _, container, _ = oppsett
    container.jobber = {"gammel": 0.0, "ny": 0.0}
    assert container._minne("gammel", 20) is None
    assert container._minne("ny", 5) is None
    assert "MAX_BUILD_TOTAL_GB" in container._minne("ny", 12)
    assert container._minne("gammel", 23) is None


def test_eldre_container_tar_en_om_gangen(oppsett):
    cfg, tj, _, _ = oppsett
    bytte.skriv_json(f"{cfg.bytte_ut}/{bytte.PULS}", {"tid": time.time(), "versjon": "0.3.1"})
    assert tj.helse()["bygg"]["samtidig"] == 1
