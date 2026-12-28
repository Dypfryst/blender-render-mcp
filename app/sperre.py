"""Låser en prosess til bestemte mapper med Landlock, og starter så programmet den skal kjøre.

    python sperre.py <oppsett.json> <program> [argumenter]

oppsett.json: {"les": [stier], "skriv": [stier]}

Sperren settes av prosessen selv, uten root, og kan ikke løsnes igjen. Den arves av alt
prosessen starter. Etterpå kan den
  - bare lese stiene i «les» og «skriv», og bare endre filer i «skriv»
  - ikke bruke TCP (verken koble til eller lytte)
  - ikke lese minnet eller miljøvariablene til andre prosesser, og ikke stoppe dem
    (det siste krever ABI 6, Linux 6.12)
Kan sperren ikke settes, startes programmet ikke. Bruker bare standardbiblioteket.
"""

from __future__ import annotations

import ctypes
import json
import os
import resource
import sys

MINSTE_ABI = 4  # Linux 6.7: filer, trunkering og TCP
SPERRE_FEIL = 97

_LAG, _REGEL, _LAAS = 444, 445, 446
_NO_NEW_PRIVS, _DUMPABLE = 38, 4

_KJOR, _SKRIV, _LES, _LES_MAPPE = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_TRUNKER, _IOCTL = 1 << 14, 1 << 15
_LESING = _KJOR | _LES | _LES_MAPPE
_FILRETTER = _KJOR | _SKRIV | _LES | _TRUNKER | _IOCTL
_ALT = (1 << 15) - 1  # alle filrettene til og med ABI 3
_TCP = 0b11
_SCOPE = 0b11  # abstrakte unix-sokler og signaler


class SperreFeil(RuntimeError):
    pass


class _Regelsett(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scope", ctypes.c_uint64)]


class _Sti(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("rett", ctypes.c_uint64), ("fd", ctypes.c_int32)]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def abi() -> int:
    """Landlock-versjonen i kjernen. 0 = finnes ikke eller er slått av."""
    if not sys.platform.startswith("linux"):
        return 0
    return max(0, _libc().syscall(_LAG, None, ctypes.c_size_t(0), ctypes.c_uint32(1)))


def skjul_prosess() -> None:
    """Gjør miljøvariablene og minnet til denne prosessen uleselig for andre med samme bruker."""
    if sys.platform.startswith("linux"):
        _libc().prctl(_DUMPABLE, 0, 0, 0, 0)


def sperr(les: list[str], skriv: list[str]) -> None:
    versjon = abi()
    if versjon < MINSTE_ABI:
        raise SperreFeil(f"Kjernen har ikke Landlock ABI {MINSTE_ABI} (fant {versjon}).")
    libc = _libc()
    fs = _ALT | (_IOCTL if versjon >= 5 else 0)
    sett = _Regelsett(fs, _TCP, _SCOPE if versjon >= 6 else 0)
    regelsett = libc.syscall(_LAG, ctypes.byref(sett), ctypes.c_size_t(24 if versjon >= 6 else 16), ctypes.c_uint32(0))
    if regelsett < 0:
        raise SperreFeil(f"Klarte ikke å lage sperren: {os.strerror(ctypes.get_errno())}")
    try:
        for stier, rett in ((les, _LESING), (skriv, _ALT)):
            for sti in stier:
                try:
                    fd = os.open(sti, os.O_PATH | os.O_CLOEXEC)
                except FileNotFoundError:
                    continue
                try:
                    r = rett if os.path.isdir(sti) else rett & _FILRETTER
                    if libc.syscall(_REGEL, regelsett, 1, ctypes.byref(_Sti(r, fd)), ctypes.c_uint32(0)):
                        raise SperreFeil(f"Klarte ikke å åpne for {sti}: {os.strerror(ctypes.get_errno())}")
                finally:
                    os.close(fd)
        if libc.prctl(_NO_NEW_PRIVS, 1, 0, 0, 0):
            raise SperreFeil("Klarte ikke å sette no_new_privs.")
        if libc.syscall(_LAAS, regelsett, ctypes.c_uint32(0)):
            raise SperreFeil(f"Klarte ikke å låse: {os.strerror(ctypes.get_errno())}")
    finally:
        os.close(regelsett)


def main() -> None:
    try:
        with open(sys.argv[1], encoding="utf-8") as f:
            oppsett = json.load(f)
        sperr(oppsett["les"], oppsett["skriv"])
    except (OSError, SperreFeil) as feil:
        print(f"SPERRE-FEIL: {feil}", flush=True)
        sys.exit(SPERRE_FEIL)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.nice(10)  # rendering og de andre tjenestene går foran
    os.execvp(sys.argv[2], sys.argv[2:])


if __name__ == "__main__":
    main()
