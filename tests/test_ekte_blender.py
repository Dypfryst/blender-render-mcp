"""Hele flyten med ekte Blender. Kjøres bare når BLENDER_TEST peker på Blender 5.3:

    BLENDER_TEST="C:/Program Files/Blender Foundation/Blender 5.3/blender.exe" pytest tests/test_ekte_blender.py

Dekker lokalt det som ligner akseptansetest 2, 3, 5 og 7 (uten Unraid og uten nvidia-smi).
"""

import os
import shutil
import subprocess
import time

import pytest

from app.config import Config
from app.ko import Ko
from app.renderer import Renderprosess
from app.tjeneste import Avvist, Tjeneste

BLENDER = os.environ.get("BLENDER_TEST")
pytestmark = pytest.mark.skipif(not BLENDER, reason="sett BLENDER_TEST til Blender 5.3 for å kjøre")
HER = os.path.dirname(os.path.abspath(__file__))


@pytest.fixture(scope="module")
def miljo(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ekte")
    data = tmp / "data"
    prosjekt = data / "prosjekter" / "test"
    subprocess.run([BLENDER, "-b", "--factory-startup", "--python", os.path.join(HER, "lag_testscene.py"), "--",
                    str(prosjekt)], check=True, capture_output=True)
    # Variant der teksturen ligger på en Z:-sti, slik den gjør når filen er lagret på PC-en
    subprocess.run([BLENDER, "-b", str(prosjekt / "scene.blend"), "--factory-startup", "--python-expr",
                    "import bpy; bpy.data.images['rutenett.png'].filepath = r'Z:\\prosjekter\\test\\teksturer\\rutenett.png';"
                    f"bpy.ops.wm.save_as_mainfile(filepath=r'{prosjekt / 'zsti.blend'}')"],
                   check=True, capture_output=True)
    cfg = Config(mcp_token="x" * 32, data_dir=data.as_posix(), config_dir=(tmp / "config").as_posix(),
                 min_free_gb=0, allow_cpu=True)
    ko = Ko(cfg.ko_db)
    renderer = Renderprosess(cfg, ko, blender=[BLENDER], nvidia=False)
    tjeneste = Tjeneste(cfg, ko, renderer, blender=[BLENDER])
    renderer.start()
    yield tjeneste, prosjekt
    renderer.stopp()


def vent(tj, jid, tidsfrist=180):
    slutt = time.time() + tidsfrist
    while time.time() < slutt:
        s = tj.status(jid)
        if s["tilstand"] in ("ferdig", "feilet", "avbrutt"):
            return s
        time.sleep(0.5)
    raise AssertionError(tj.status(jid))


@pytest.mark.parametrize("motor", ["CYCLES", "BLENDER_EEVEE"])
def test_ett_bilde_med_z_tekstur(miljo, motor):
    tj, prosjekt = miljo
    svar = tj.send_render(r"Z:\prosjekter\test\zsti.blend", navn=f"ekte {motor}", motor=motor, bilder="5",
                          opplosning_prosent=50, samples=4)
    s = vent(tj, svar["jobb_id"])
    if motor == "BLENDER_EEVEE" and s["tilstand"] == "feilet":
        # Uten GPU (f.eks. i GitHub Actions) skal EEVEE feile med tydelig melding (akseptansetest 3)
        assert "CYCLES" in s["feilmelding"], s
        return
    assert s["tilstand"] == "ferdig", s
    assert os.path.getsize(f"{svar['jobbmappe']['linux']}/bilder/bilde_0005.png") > 1000


def test_animasjon_med_steg_og_kopi(miljo):
    tj, prosjekt = miljo
    svar = tj.send_render(r"Z:\prosjekter\test\scene.blend", navn="animasjon", motor="CYCLES", bilder="1-3",
                          opplosning_prosent=25, samples=2)
    # Originalen endres etter innsending: skal ikke påvirke jobben
    (prosjekt / "teksturer" / "rutenett.png").write_bytes(b"odelagt")
    s = vent(tj, svar["jobb_id"])
    assert s["tilstand"] == "ferdig", s
    assert s["bilde"] == "3 av 3"
    assert sorted(os.listdir(f"{svar['jobbmappe']['linux']}/bilder")) == [f"bilde_000{i}.png" for i in (1, 2, 3)]


def test_manglende_tekstur_avvises(miljo):
    tj, prosjekt = miljo
    subprocess.run([BLENDER, "-b", str(prosjekt / "scene.blend"), "--factory-startup", "--python-expr",
                    "import bpy; bpy.data.images['rutenett.png'].filepath = r'Z:\\prosjekter\\borte\\x.png';"
                    f"bpy.ops.wm.save_as_mainfile(filepath=r'{prosjekt / 'mangler.blend'}')"],
                   check=True, capture_output=True)
    with pytest.raises(Avvist, match="borte"):
        tj.send_render(r"Z:\prosjekter\test\mangler.blend")


HUS = """
import bpy
from byggmiljo import sti, lagre
bpy.ops.wm.read_factory_settings(use_empty=True)
bilde = bpy.data.images.load(sti(r"B:\\prosjekter\\test\\teksturer\\rutenett.png"))
mat = bpy.data.materials.new("Vegg")
mat.use_nodes = True
node = mat.node_tree.nodes.new("ShaderNodeTexImage")
node.image = bilde
mat.node_tree.links.new(node.outputs[0], mat.node_tree.nodes["Principled BSDF"].inputs[0])
bpy.ops.mesh.primitive_cube_add(size=2)
bpy.context.object.data.materials.append(mat)
bpy.ops.object.light_add(type="SUN", location=(3, -3, 5))
bpy.ops.object.camera_add(location=(6, -6, 4), rotation=(1.1, 0, 0.785))
bpy.context.scene.camera = bpy.context.object
bpy.context.scene.render.engine = "CYCLES"
bpy.context.scene.render.resolution_x = bpy.context.scene.render.resolution_y = 64
lagre("hus.blend")
resultat = {"objekter": len(bpy.data.objects), "bilde": bilde.filepath}
"""


def test_bygg_og_rendre_uten_pc(miljo):
    """Modellen bygges i jobben, og filen den lagrer, går rett til send_render."""
    tj, prosjekt = miljo
    teksturer = prosjekt / "teksturer"
    tj.bygger.start()
    svar = tj.bygg(prosjekt="test", vent_sekunder=0, skript=(
        "import bpy; from byggmiljo import sti\n"
        "b = bpy.data.images.new('rutenett', 8, 8); b.filepath_raw = sti('teksturer/rutenett.png')\n"
        "b.file_format = 'PNG'; b.save()"))
    assert vent(tj, svar["jobb_id"])["tilstand"] == "ferdig", tj.status(svar["jobb_id"])
    assert (teksturer / "rutenett.png").stat().st_size > 50
    s = vent(tj, tj.bygg(prosjekt="test", skript=HUS, skript_fil="skript/hus.py")["jobb_id"])
    assert s["tilstand"] == "ferdig", s
    assert s["resultat"] == {"objekter": 3, "bilde": "//teksturer/rutenett.png"}
    assert (prosjekt / "skript" / "hus.py").read_text(encoding="utf-8") == HUS
    r = tj.send_render("B:\\prosjekter\\test\\hus.blend", motor="CYCLES", bilder="1", samples=1)
    assert vent(tj, r["jobb_id"])["tilstand"] == "ferdig", tj.status(r["jobb_id"])


def test_aapne_fil_og_feil_i_skript(miljo):
    tj, prosjekt = miljo
    s = vent(tj, tj.bygg(prosjekt="test", blend_fil="hus.blend",
                         skript="import bpy\nresultat = sorted(o.type for o in bpy.data.objects)")["jobb_id"])
    assert s["resultat"] == ["CAMERA", "LIGHT", "MESH"], s
    s = vent(tj, tj.bygg(prosjekt="test", skript="import bpy\nbpy.data.objects['Finnes ikke']")["jobb_id"])
    assert s["tilstand"] == "feilet" and "Finnes ikke" in s["feilmelding"] and "linje 2" in s["feilmelding"], s


LENKET = r"""
import bpy, os
rot = r"ROT"
bpy.ops.wm.read_factory_settings(use_empty=True)
os.makedirs(rot + "/bib", exist_ok=True); os.makedirs(rot + "/by", exist_ok=True)
b = bpy.data.images.new("roed", 8, 8); b.pixels = [1.0, 0.0, 0.0, 1.0] * 64
b.filepath_raw = rot + "/bib/roed.png"; b.file_format = "PNG"; b.save()
m = bpy.data.materials.new("Roed"); m.use_nodes = True
t = m.node_tree.nodes.new("ShaderNodeTexImage"); t.image = b; e = m.node_tree.nodes.new("ShaderNodeEmission")
m.node_tree.links.new(t.outputs[0], e.inputs[0])
m.node_tree.links.new(e.outputs[0], next(n for n in m.node_tree.nodes if n.type == "OUTPUT_MATERIAL").inputs[0])
bpy.ops.mesh.primitive_plane_add(size=20); o = bpy.context.object; o.name = "Vegg"; o.data.materials.append(m)
k = bpy.data.collections.new("Vegger"); k.objects.link(o); k.use_fake_user = True
b.filepath = "B:\\prosjekter\\bib\\roed.png"
bpy.ops.wm.save_as_mainfile(filepath=rot + "/bib/vegg.blend")
bpy.ops.wm.read_factory_settings(use_empty=True)
with bpy.data.libraries.load(rot + "/bib/vegg.blend", link=True) as (fra, til): til.collections = ["Vegger"]
i = bpy.data.objects.new("Her", None); i.instance_type = "COLLECTION"; i.instance_collection = til.collections[0]
s = bpy.context.scene; s.collection.objects.link(i)
bpy.ops.object.camera_add(location=(0, 0, 5)); s.camera = bpy.context.object
s.render.engine = "CYCLES"; s.cycles.samples = 1; s.render.resolution_x = s.render.resolution_y = 32
s.view_settings.view_transform = "Standard"
bpy.ops.wm.save_as_mainfile(filepath=rot + "/by/by.blend")
"""


def farge(bilde) -> list[float]:
    """Fargen midt i bildet, lest med Blender."""
    ut = subprocess.run([BLENDER, "-b", "--factory-startup", "--python-expr",
                         f"import bpy; b = bpy.data.images.load(r'{bilde}'); n = (16 * 32 + 16) * 4; print('FARGE', *b.pixels[n:n + 3])"],
                        check=True, capture_output=True, text=True).stdout
    return [float(x) for x in next(l for l in ut.splitlines() if l.startswith("FARGE")).split()[1:]]


def test_lenkede_filer_er_med_paa_serveren_og_paa_pc(miljo, tmp_path):
    """02.01.2027: PC-en leverte bilder uten trær, folk og møbler, fordi de lenkede filene hadde /data-stier."""
    from pc.hjelper import Hjelper as Pc

    tj, prosjekt = miljo
    rot = prosjekt.parent
    subprocess.run([BLENDER, "-b", "--factory-startup", "--python-expr", LENKET.replace("ROT", rot.as_posix())],
                   check=True, capture_output=True)
    svar = tj.send_render("B:\\prosjekter\\by\\by.blend", bilder="1", samples=1)
    assert [a for a in svar["advarsler"] if "mangler" in a] == [] and len(svar["advarsler"]) == 1, svar
    assert tj.ko.hent(svar["jobb_id"])["info"]["mb_aa_aapne"] >= 0
    s = vent(tj, svar["jobb_id"])
    assert s["tilstand"] == "ferdig", s
    mappe = svar["jobbmappe"]["linux"]
    roed, *resten = farge(f"{mappe}/bilder/bilde_0001.png")
    assert roed > .9 and max(resten) < .1

    # PC-en ser den samme mappen et annet sted, og originalen er ikke der serveren sa
    pc_rot = tmp_path / "B"
    shutil.copytree(rot.parent, pc_rot)
    (rot / "bib" / "vegg.blend").rename(rot / "bib" / "flyttet.blend")
    try:
        pc = Pc({"url": "http://127.0.0.1:9", "token": "x", "data": str(pc_rot), "blender": "", "tillat_cpu": True}, blender=[BLENDER])
        pc._kall = lambda *a, **k: {"fortsett": True}
        jobb = {"jobb_id": svar["jobb_id"], "format": "PNG", "bilder": [1], "ferdige": [], "maks_bildeminutter": 5,
                "stier": {"data_dir": tj.cfg.data_dir, "win_prefix": tj.cfg.win_prefix, "unc_prefix": tj.cfg.unc_prefix}}
        paa_pc = (pc_rot / "render" / svar["jobb_id"]).as_posix()

        def render(navn):
            (tmp_path / navn).mkdir()
            os.remove(f"{paa_pc}/bilder/bilde_0001.png") if os.path.exists(f"{paa_pc}/bilder/bilde_0001.png") else None
            return pc._render(jobb, paa_pc, (tmp_path / navn).as_posix())

        assert render("en") == {"ok": True, "feil": ""}
        assert farge(f"{paa_pc}/bilder/bilde_0001.png")[0] > .9

        os.remove(pc_rot / "prosjekter" / "bib" / "roed.png")
        svar2 = render("to")
        assert not svar2["ok"] and svar2["feil"].startswith("Mangler på denne maskinen") and "roed.png i vegg.blend" in svar2["feil"]
        os.remove(pc_rot / "prosjekter" / "bib" / "vegg.blend")
        svar3 = render("tre")
        assert not svar3["ok"] and "Lenket fil vegg.blend" in svar3["feil"], svar3
        assert not os.path.exists(f"{paa_pc}/bilder/bilde_0001.png")  # hellere ikke noe bilde enn et ufullstendig bilde
    finally:
        (rot / "bib" / "flyttet.blend").rename(rot / "bib" / "vegg.blend")


def test_det_som_manglet_fra_for_stopper_ikke_jobben(miljo):
    tj, prosjekt = miljo
    rot = prosjekt.parent
    os.remove(rot / "bib" / "roed.png")
    svar = tj.send_render("B:\\prosjekter\\by\\by.blend", bilder="1", samples=1)
    assert any("mangler allerede" in a and "roed.png i vegg.blend" in a for a in svar["advarsler"]), svar
    assert vent(tj, svar["jobb_id"])["tilstand"] == "ferdig"
