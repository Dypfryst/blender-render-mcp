"""Bygge-jobber: skriptet kjøres på ordentlig med sperren på, men uten bpy (falsk Blender)."""

import os
import socket
import sys
import threading
import time

import pytest

from app import sperre
from app.config import Config
from app.ko import Ko
from app.renderer import Renderprosess
from app.tjeneste import Avvist, Tjeneste

FALSK = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "falsk_blender.py")]
trenger_sperre = pytest.mark.skipif(sperre.abi() < sperre.MINSTE_ABI, reason="kjernen mangler Landlock ABI 4")
pytestmark = trenger_sperre


@pytest.fixture
def oppsett(tmp_path):
    data = tmp_path / "data"
    for navn in ("hus", "modellbibliotek"):
        (data / "prosjekter" / navn).mkdir(parents=True)
    (data / "prosjekter" / "modellbibliotek" / "bil.txt").write_text("bil")
    (data / "backup").mkdir()
    (data / "backup" / "passord.txt").write_text("hemmelig")
    cfg = Config(mcp_token="hemmelig-nokkel-" * 2, data_dir=data.as_posix(), config_dir=(tmp_path / "config").as_posix(),
                 min_free_gb=0)
    ko = Ko(cfg.ko_db)
    tj = Tjeneste(cfg, ko, Renderprosess(cfg, ko, blender=FALSK, nvidia=False), blender=FALSK)
    tj.bygger.start()
    yield cfg, tj, data
    tj.bygger.stopp()


def kjor(tj, skript="", **kw):
    svar = tj.bygg(**{"prosjekt": "hus", "skript": skript, "vent_sekunder": 20, **kw})
    assert svar["tilstand"] in ("ferdig", "feilet"), svar
    return svar


def test_bygger_og_svarer_med_en_gang(oppsett):
    cfg, tj, data = oppsett
    s = kjor(tj, "import sys\nfrom byggmiljo import sti, PROSJEKT\nopen('vegg.txt','w').write('æøå')\nprint('hei')\n"
                 "resultat = {'arg': sys.argv[1:], 'sti': sti('B:\\\\prosjekter\\\\modellbibliotek'),"
                 " 'bil': open(sti('B:\\\\prosjekter\\\\modellbibliotek\\\\bil.txt')).read()}", argumenter=["a b", "c"])
    assert s["tilstand"] == "ferdig", s
    assert s["resultat"] == {"arg": ["a b", "c"], "sti": f"{cfg.prosjekter_dir}/modellbibliotek", "bil": "bil"}
    assert s["endrede_filer"] == {"antall": 1, "filer": ["B:\\prosjekter\\hus\\vegg.txt"]}
    assert "hei" in s["siste_loggrader"]
    assert (data / "prosjekter" / "hus" / "vegg.txt").read_text(encoding="utf-8") == "æøå"
    assert not os.path.exists(s["jobbmappe"]["linux"] + "/tmp")


@pytest.mark.parametrize("skript", [
    "open(D + '/backup/passord.txt').read()",
    "import os; os.listdir(D + '/backup')",
    "import os; os.listdir(D)",
    "open(D + '/prosjekter/modellbibliotek/bil.txt', 'w')",
    "import os; os.truncate(D + '/prosjekter/modellbibliotek/bil.txt', 0)",
    "import os; os.remove(D + '/prosjekter/modellbibliotek/bil.txt')",
    "import os; os.rename(D + '/prosjekter/modellbibliotek/bil.txt', 'bil.txt')",
    "import os; os.symlink(D + '/backup', 'snarvei'); os.listdir('snarvei')",
    "import os; os.link(D + '/backup/passord.txt', 'kopi.txt')",
    "import os; os.listdir(D + '/../config')",
    "import subprocess; subprocess.run(['cat', D + '/backup/passord.txt'], check=True)",
    "open('/etc/nytt', 'w')",
])
def test_sperren_stopper(oppsett, skript):
    cfg, tj, data = oppsett
    s = kjor(tj, "import os\nD = os.environ['BYGG_DATA']\n" + skript)
    assert s["tilstand"] == "feilet", s
    assert any(o in s["feilmelding"] for o in ("PermissionError", "CalledProcessError", "Invalid cross-device link")), s
    assert (data / "prosjekter" / "modellbibliotek" / "bil.txt").read_text() == "bil"
    assert (data / "backup" / "passord.txt").read_text() == "hemmelig"


def test_ingen_nettverk(oppsett):
    _, tj, _ = oppsett
    with socket.create_server(("127.0.0.1", 0)) as tjener:
        port = tjener.getsockname()[1]
        s = kjor(tj, f"import socket; socket.create_connection(('127.0.0.1', {port}), 3)")
        assert s["tilstand"] == "feilet" and "PermissionError" in s["feilmelding"], s


def test_ser_ikke_nokkelen_eller_tjenesten(oppsett, monkeypatch):
    _, tj, _ = oppsett
    monkeypatch.setenv("MCP_TOKEN", "hemmelig-nokkel")
    s = kjor(tj, "import os\nresultat = dict(os.environ)")
    assert "MCP_TOKEN" not in s["resultat"] and "hemmelig-nokkel" not in str(s["resultat"])
    if os.geteuid() != 0:  # root slipper forbi; containeren kjører som 99
        s = kjor(tj, f"open('/proc/{os.getpid()}/environ', 'rb').read()")
        assert "PermissionError" in s["feilmelding"], s
    if sperre.abi() >= 6:
        s = kjor(tj, f"import os; os.kill({os.getpid()}, 0)")
        assert "PermissionError" in s["feilmelding"], s


def test_bibliotek_kan_velges_som_prosjekt(oppsett):
    _, tj, data = oppsett
    assert kjor(tj, "open('ny.txt','w').write('x')", prosjekt="modellbibliotek")["tilstand"] == "ferdig"
    assert (data / "prosjekter" / "modellbibliotek" / "ny.txt").exists()


def test_skript_lagres_og_kjores_igjen(oppsett):
    _, tj, data = oppsett
    (data / "prosjekter" / "hus" / "skript").mkdir()
    (data / "prosjekter" / "hus" / "skript" / "maal.py").write_text("BREDDE = 7")
    kode = "import maal\nresultat = maal.BREDDE"
    assert kjor(tj, kode, skript_fil="skript/vegg.py")["resultat"] == 7
    assert (data / "prosjekter" / "hus" / "skript" / "vegg.py").read_text() == kode
    assert kjor(tj, skript_fil="B:\\prosjekter\\hus\\skript\\vegg.py")["resultat"] == 7


@pytest.mark.parametrize("kw,melding", [
    ({"prosjekt": "../backup"}, "Ugyldig prosjekt"),
    ({"prosjekt": ".."}, "Ugyldig prosjekt"),
    ({"prosjekt": "huss"}, "finnes ikke.*hus, modellbibliotek"),
    ({"skript": ""}, "Send skriptet"),
    ({"skript_fil": "../modellbibliotek/x.py"}, r"\.\."),
    ({"skript_fil": "/data2/x.py"}, "ligger ikke under"),
    ({"skript_fil": "x.txt"}, r"\.py"),
    ({"blend_fil": "mangler.blend"}, "Fant ikke"),
    ({"maks_minutter": 999}, "MAX_BUILD_MINUTES"),
])
def test_avvises(oppsett, kw, melding):
    _, tj, _ = oppsett
    with pytest.raises(Avvist, match=melding):
        tj.bygg(**{"prosjekt": "hus", "skript": "pass", **kw})


def test_lenke_ut_av_prosjektet_avvises(oppsett):
    _, tj, data = oppsett
    os.symlink(data / "backup", data / "prosjekter" / "lenke")
    with pytest.raises(Avvist, match="lenke"):
        tj.bygg(prosjekt="lenke", skript="pass")
    os.symlink(data / "backup", data / "prosjekter" / "hus" / "ut")
    with pytest.raises(Avvist, match="symbolsk lenke"):
        tj.bygg(prosjekt="hus", skript="pass", skript_fil="ut/x.py")


def test_nytt_prosjekt(oppsett):
    _, tj, data = oppsett
    assert kjor(tj, "open('a','w')", prosjekt="Hytte på fjellet", nytt_prosjekt=True)["tilstand"] == "ferdig"
    assert (data / "prosjekter" / "Hytte på fjellet" / "a").exists()


def test_feil_i_skriptet_gir_linje(oppsett):
    _, tj, _ = oppsett
    s = kjor(tj, "x = 1\nx.finnes_ikke()")
    assert s["tilstand"] == "feilet" and "AttributeError" in s["feilmelding"] and "linje 2" in s["feilmelding"]


def test_avbryt_tidsgrense_og_underprosesser(oppsett):
    _, tj, _ = oppsett
    jid = tj.bygg(prosjekt="hus", skript="import subprocess\nsubprocess.run(['sleep', '61'])")["jobb_id"]
    time.sleep(1)
    assert tj.status(jid)["tilstand"] == "kjører"
    assert tj.avbryt(jid)["tilstand"] == "avbrutt"
    s = kjor(tj, "import time; time.sleep(60)", maks_minutter=0.02)
    assert s["tilstand"] == "feilet" and "ble stoppet" in s["feilmelding"], s
    s = kjor(tj, "import subprocess; subprocess.Popen(['sleep', '62'])")
    assert s["tilstand"] == "ferdig"
    igjen = [p for p in os.listdir("/proc") if p.isdigit() and _kommando(p) in (["sleep", "61"], ["sleep", "62"])]
    assert igjen == []


def _kommando(pid):
    try:
        with open(f"/proc/{pid}/cmdline") as f:
            return f.read().split("\0")[:2]
    except OSError:
        return []


def test_minnegrense(oppsett):
    cfg, tj, _ = oppsett
    cfg.max_build_gb = 0.2
    s = kjor(tj, "import time\nx = bytearray(400_000_000)\nx[::4096] = b'1' * len(x[::4096])\ntime.sleep(20)")
    assert s["tilstand"] == "feilet" and "MAX_BUILD_GB" in s["feilmelding"], s


def test_uten_landlock_er_bygging_av(oppsett, monkeypatch):
    cfg, tj, _ = oppsett
    monkeypatch.setattr(sperre, "abi", lambda: 0)
    assert tj.helse()["bygg"]["klar"] is False
    with pytest.raises(Avvist, match="Landlock"):
        tj.bygg(prosjekt="hus", skript="pass")


def test_ko_deles_og_omstart_kjorer_ikke_om_igjen(oppsett):
    cfg, tj, data = oppsett
    ider = [tj.bygg(prosjekt="hus", skript=f"open('rekke','a').write('{i}')")["jobb_id"] for i in range(3)]
    frist = time.time() + 20
    while tj.status(ider[-1])["tilstand"] != "ferdig" and time.time() < frist:
        time.sleep(0.1)
    assert (data / "prosjekter" / "hus" / "rekke").read_text() == "012"
    assert len(tj.koen()["bygg"]["siste_ferdige"]) == 3
    ko = Ko(cfg.bygg_db + "2", prefiks="bygg-")
    j = ko.ny_jobb("x", "x", {}, "normal", cfg.bygg_dir)
    ko.klar(j["jobb_id"], {}, [], [])
    ko.neste()
    assert ko.feil_etter_omstart("stoppet") == [j["jobb_id"]]
    assert ko.hent(j["jobb_id"])["tilstand"] == "feilet" and ko.ventende() == []


def test_bilder_vises_men_lenker_folges_ikke(oppsett, monkeypatch):
    _, tj, data = oppsett
    from app import bygg as modul
    vist = []

    def visning(kilde, maal):
        vist.append(os.path.basename(kilde))
        open(maal, "wb").write(b"jpg")

    monkeypatch.setattr(modul.media, "forhandsvisning", visning)
    s = kjor(tj, "import os\nfrom byggmiljo import UT\nopen(UT + '/a.png', 'wb').write(b'x')\n"
                 "os.symlink('/etc/hostname', UT + '/b.png')\nos.symlink('/etc/hostname', UT + '/resultat.json')")
    svar, bilder = tj.resultat(s["jobb_id"])
    assert vist == ["a.png"] and len(bilder) == 1
    assert "resultat" not in svar


def test_samtidige_kall(oppsett):
    _, tj, _ = oppsett
    svar = []
    trader = [threading.Thread(target=lambda i=i: svar.append(kjor(tj, f"resultat = {i}")["resultat"])) for i in range(4)]
    [t.start() for t in trader]
    [t.join() for t in trader]
    assert sorted(svar) == [0, 1, 2, 3]
