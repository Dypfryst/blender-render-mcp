"""Hele flyten med ekte Blender. Kjøres bare når BLENDER_TEST peker på Blender 5.3:

    BLENDER_TEST="C:/Program Files/Blender Foundation/Blender 5.3/blender.exe" pytest tests/test_ekte_blender.py

Dekker lokalt det som ligner akseptansetest 2, 3, 5 og 7 (uten Unraid og uten nvidia-smi).
"""

import os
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
