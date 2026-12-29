"""Mappene render-tjenesten og byggecontaineren utveksler filer gjennom.

    inn/<jobb>.json        skrives av render-tjenesten, bare lesbar for byggecontaineren.
                           Fjernes filen, skal jobben stoppes.
    ut/_puls.json          byggecontaineren er i live
    ut/<jobb>/             logg.txt, svar.json og ut/ (det skriptet lagde)

Et byggeskript kan endre alt i ut/. Render-tjenesten leser derfor aldri gjennom lenker der,
bare vanlige filer og bare opp til en grense.
"""

from __future__ import annotations

import json
import os
import shutil
import stat

PULS = "_puls.json"


def les_trygt(rot: str, *deler: str, maks: int) -> bytes | None:
    """Innholdet i en vanlig fil under rot, uten å følge lenker i noen del av stien."""
    fd = None
    try:
        fd = os.open(rot, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        for del_ in deler[:-1]:
            ny = os.open(del_, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = ny
        fil = os.open(deler[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        with os.fdopen(fil, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > maks:
                return None
            data = f.read(maks + 1)
            return data if len(data) <= maks else None
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def les_json(rot: str, *deler: str, maks: int = 1_000_000) -> dict | None:
    data = les_trygt(rot, *deler, maks=maks)
    try:
        svar = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        return None
    return svar if isinstance(svar, dict) else None


def filnavn(rot: str, *deler: str) -> list[str]:
    """Navnene i en mappe under rot, uten å følge lenker."""
    fd = None
    try:
        fd = os.open(rot, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        for del_ in deler:
            ny = os.open(del_, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = ny
        return sorted(os.listdir(fd))
    except OSError:
        return []
    finally:
        if fd is not None:
            os.close(fd)


def skriv_json(sti: str, innhold: dict) -> None:
    tmp = f"{sti}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(innhold, f, ensure_ascii=False)
    os.replace(tmp, sti)


def fjern(sti: str) -> None:
    try:
        os.unlink(sti)
    except FileNotFoundError:
        pass


def fjern_mappe(sti: str) -> None:
    if os.path.islink(sti):
        fjern(sti)
    else:
        shutil.rmtree(sti, ignore_errors=True)
