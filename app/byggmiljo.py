r"""Hjelp til byggeskript. Kjøres i Blenders Python: «from byggmiljo import sti, lagre».

    sti(r"B:\prosjekter\modellbibliotek")  -> /data/prosjekter/modellbibliotek
    lagre("hus.blend")                     -> lagrer i prosjektmappen med relative stier
    PROSJEKT, PROSJEKTER, UT               -> prosjektmappen, alle prosjektene, jobbens egen mappe
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from stier import til_linux  # noqa: E402

PROSJEKT = os.environ.get("BYGG_PROSJEKT", "")
PROSJEKTER = os.environ.get("BYGG_PROSJEKTER", "")
UT = os.environ.get("BYGG_UT", "")


def sti(tekst: str) -> str:
    """Windows-sti eller /data-sti til Linux-sti. En relativ sti gjelder fra prosjektmappen."""
    s = str(tekst)
    if s.startswith(("/", "\\\\")) or s[1:2] == ":":
        return til_linux(s, os.environ["BYGG_DATA"], os.environ["BYGG_WIN"], os.environ["BYGG_UNC"])
    return os.path.join(PROSJEKT, s.replace("\\", "/"))


def lagre(tekst: str) -> str:
    """Lagrer .blend-filen med relative stier, så den også kan åpnes på PC-en."""
    import bpy

    fil = sti(tekst)
    os.makedirs(os.path.dirname(fil), exist_ok=True)
    bpy.context.preferences.filepaths.save_version = 0
    bpy.ops.wm.save_as_mainfile(filepath=fil)
    if any(b.filepath and not b.filepath.startswith("//") and not b.packed_file for b in bpy.data.images) or bpy.data.libraries:
        bpy.ops.file.make_paths_relative()
        bpy.ops.wm.save_mainfile()
    return fil
