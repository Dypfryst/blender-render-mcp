"""Kjører ett byggeskript i Blender og passer på tid og minne. Brukes både av render-tjenesten
(med Landlock) og av byggecontaineren."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Callable

from .config import Config

MAKS_LOGG = 20_000_000
SYSTEMMAPPER = ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt", "/proc", "/sys/devices/system",
                "/dev/urandom", "/dev/random", "/dev/zero"]


def kommando(cfg: Config, blender: list[str], inn: dict, mappe: str, skript_fil: str, laas: bool) -> tuple[list[str], dict[str, str]]:
    app = cfg.app_dir.replace("\\", "/")
    kall = [*blender, "-b", *([inn["blend_fil"]] if inn["blend_fil"] else []), "--factory-startup",
            "--disable-autoexec", "--python-exit-code", "2", "--python", f"{app}/kjor_bygg.py"]
    # Miljøet bygges fra bunnen, så MCP_TOKEN og de andre innstillingene ikke følger med
    miljo = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "TZ": os.environ.get("TZ", ""),
        "HOME": f"{mappe}/tmp", "TMPDIR": f"{mappe}/tmp", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1", "BYGG_PROSJEKT": inn["prosjekt"], "BYGG_PROSJEKTER": cfg.prosjekter_dir,
        "BYGG_UT": f"{mappe}/ut", "BYGG_LAGRE_SOM": inn["lagre_som"], "BYGG_ARG": json.dumps(inn["argumenter"]),
        "BYGG_SKRIPT": skript_fil, "BYGG_DATA": cfg.data_dir, "BYGG_WIN": cfg.win_prefix, "BYGG_UNC": cfg.unc_prefix,
    }
    programmer = {os.path.dirname(os.path.realpath(shutil.which(d) or d)) for d in blender}
    oppsett = {
        "landlock": laas,
        "les": [*SYSTEMMAPPER, app, sys.prefix, sys.base_prefix, *sorted(programmer), cfg.prosjekter_dir, skript_fil],
        "skriv": [inn["prosjekt"], f"{mappe}/ut", f"{mappe}/tmp", "/dev/null", "/dev/shm"],
    }
    with open(f"{mappe}/sperre.json", "w", encoding="utf-8") as f:
        json.dump(oppsett, f, ensure_ascii=False, indent=1)
    return [sys.executable, "-I", f"{app}/sperre.py", f"{mappe}/sperre.json", *kall], miljo


def kjor(cfg: Config, blender: list[str], inn: dict, mappe: str, skript_fil: str, logg, laas: bool,
         skal_stoppe: Callable[[], bool], sjekk_minne: Callable[[float], str | None] = lambda gb: None) -> dict:
    """{"ok": bool, "avbrutt": bool, "feil": tekst eller None}. sjekk_minne får minnebruken og svarer med en grunn til å stoppe."""
    kall, miljo = kommando(cfg, blender, inn, mappe, skript_fil, laas)
    start = time.time()
    funn: dict = {"feil": None}
    prosess = subprocess.Popen(kall, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                               text=True, encoding="utf-8", errors="replace", bufsize=1, env=miljo,
                               cwd=inn["prosjekt"], start_new_session=True)
    leser = threading.Thread(target=_les_logg, args=(prosess, logg, funn), daemon=True)
    leser.start()
    stoppet, avbrutt, sist_disk = None, False, start
    while True:
        try:
            prosess.wait(0.25)
            break
        except subprocess.TimeoutExpired:
            pass
        if skal_stoppe():
            avbrutt = True
        elif time.time() - start > inn["maks_minutter"] * 60:
            stoppet = f"Skriptet gikk lenger enn {inn['maks_minutter']:g} min og ble stoppet."
        elif (gb := _minne_gb(prosess.pid)) > cfg.max_build_gb:
            stoppet = f"Skriptet brukte {gb:.0f} GB minne, over grensen på {cfg.max_build_gb:g} GB (MAX_BUILD_GB)."
        elif grunn := sjekk_minne(gb):
            stoppet = grunn
        elif time.time() - sist_disk > 3:
            sist_disk = time.time()
            stoppet = _full_disk(cfg, mappe, inn["prosjekt"])
        if stoppet or avbrutt:
            _drep_gruppe(prosess.pid)
            prosess.wait()
            break
    _drep_gruppe(prosess.pid)  # underprosesser skriptet kan ha latt ligge
    _drep_jobb(mappe)  # og de som har egen gruppe. De holder ellers loggen åpen
    leser.join(10)
    kode = prosess.returncode
    logg.write(f"Avsluttet med kode {kode} etter {time.time() - start:.1f} s\n")
    logg.flush()
    if avbrutt:
        return {"ok": False, "avbrutt": True, "feil": None}
    if stoppet or kode:
        if kode == -signal.SIGKILL and not stoppet:
            stoppet = "Blender ble stoppet av systemet, trolig fordi minnet tok slutt."
        return {"ok": False, "avbrutt": False, "feil": stoppet or funn["feil"] or
                f"Blender stoppet med feilkode {kode}. Se loggradene."}
    return {"ok": True, "avbrutt": False, "feil": None}


def _full_disk(cfg: Config, mappe: str, prosjekt: str) -> str | None:
    if (gb := _stoerrelse_gb(mappe)) > cfg.max_build_ut_gb:
        return f"Skriptet la {gb:.0f} GB i UT og TMP, over grensen på {cfg.max_build_ut_gb:g} GB (MAX_BUILD_UT_GB)."
    for sti in (mappe, prosjekt):
        try:
            ledig = shutil.disk_usage(sti).free / 1024**3
        except OSError:
            continue
        if ledig < cfg.min_free_gb:
            return f"Bare {ledig:.0f} GB ledig disk, under grensen på {cfg.min_free_gb:g} GB (MIN_FREE_GB). Skriptet ble stoppet."
    return None


def _stoerrelse_gb(mappe: str) -> float:
    sum_ = 0
    for rot, _, navn in os.walk(mappe):
        for n in navn:
            try:
                sum_ += os.lstat(f"{rot}/{n}").st_blocks * 512
            except OSError:
                pass
    return sum_ / 1024**3


def _les_logg(prosess: subprocess.Popen, logg, funn: dict) -> None:
    skrevet = 0
    try:
        while linje := prosess.stdout.readline(10_000):
            for merke in ("BYGG-FEIL:", "SPERRE-FEIL:"):
                if linje.startswith(merke):
                    funn["feil"] = linje[len(merke):].strip()[:1000]
            if skrevet < MAKS_LOGG:
                skrevet += len(linje.encode("utf-8", "replace"))
                logg.write(linje if skrevet < MAKS_LOGG else "\n[Loggen er full. Resten er utelatt.]\n")
                logg.flush()
    except ValueError:  # loggen er lukket
        pass


def _minne_gb(pid: int) -> float:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as f:
            for linje in f:
                if linje.startswith("VmRSS:"):
                    return int(linje.split()[1]) / 1024**2
    except (OSError, ValueError):
        pass
    return 0.0


def _drep_jobb(mappe: str) -> None:
    """Stopper prosesser jobben har sluppet løs, kjent igjen på miljøet de arvet. Andre jobber røres ikke."""
    merke = f"BYGG_UT={mappe}/ut".encode()
    for pid in [p for p in os.listdir("/proc") if p.isdigit()] if os.path.isdir("/proc") else []:
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                if merke in f.read().split(b"\0"):
                    os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass


def _drep_gruppe(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
