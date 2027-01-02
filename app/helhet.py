"""Finner det en .blend-fil mangler på denne maskinen. Kjøres inne i Blender av pakk.py og forbered.py.

Blender rendrer videre uten å feile når en lenket fil eller en tekstur er borte: tingene er bare ikke med i
bildet. pakk.py noterer derfor hva som manglet allerede i originalen, og forbered.py stopper jobben når noe
mer mangler der den rendres. Navnene er like på serveren og PC-en, så listene kan sammenlignes.
"""

import os
import posixpath

import bpy
from stier import UgyldigSti, til_linux


def _filnavn(sti: str) -> str:
    return posixpath.basename(sti.replace("\\", "/"))


def oversett_lenkede_bilder(rot: str, data_dir: str, win_prefix: str, unc_prefix: str) -> int:
    """Bilder inne i lenkede filer kan ha stier fra en annen maskin. De rettes i minnet, aldri i originalen.

    rot er den delte mappen slik denne maskinen ser den (/data på serveren, B:/ på PC-en).
    """
    antall = 0
    for bilde in bpy.data.images:
        if not bilde.library or bilde.packed_file or not bilde.filepath or bilde.filepath.startswith("//"):
            continue
        try:
            under_data = til_linux(bilde.filepath, data_dir, win_prefix, unc_prefix)
        except UgyldigSti:
            continue
        ny = rot.rstrip("/\\") + under_data[len(data_dir.rstrip("/")):]
        if ny != bilde.filepath.replace("\\", "/"):
            bilde.filepath = ny
            antall += 1
    return antall


def _bilde_finnes(bilde) -> bool:
    sti = bpy.path.abspath(bilde.filepath, library=bilde.library).replace("\\", "/")
    if bilde.source == "TILED":
        return any(os.path.exists(sti.replace("<UDIM>", str(f.number))) for f in bilde.tiles)
    return os.path.exists(sti)


def mangler() -> list[str]:
    """Lenkede filer, ting som er borte fra dem, og teksturer som ikke finnes. Sortert, uten stier."""
    funn = {f"Lenket fil {_filnavn(b.filepath)}" for b in bpy.data.libraries if b.is_missing}
    for navn in dir(bpy.data):
        samling = getattr(bpy.data, navn, None)
        if not isinstance(samling, bpy.types.bpy_prop_collection) or navn == "libraries":
            continue
        for id_ in samling:
            if not isinstance(id_, bpy.types.ID):
                break
            if id_.library and id_.is_missing and not id_.library.is_missing:
                funn.add(f"«{id_.name}» i {_filnavn(id_.library.filepath)}")
    for bilde in bpy.data.images:
        if (bilde.users and bilde.filepath and not bilde.packed_file and not bilde.is_missing
                and bilde.source in ("FILE", "SEQUENCE", "MOVIE", "TILED") and not _bilde_finnes(bilde)):
            hvor = f" i {_filnavn(bilde.library.filepath)}" if bilde.library else ""
            funn.add(f"Bilde {_filnavn(bilde.filepath)}{hvor}")
    return sorted(funn)


def kort_liste(ting: list[str], maks: int = 5) -> str:
    return ", ".join(ting[:maks]) + (f" og {len(ting) - maks} til" if len(ting) > maks else "")
