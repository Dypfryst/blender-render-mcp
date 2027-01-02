"""Kjører på Windows-PC-en. Spør render-tjenesten om renderjobber, og kjører dem i Blender uten vindu.

    py -m pc.hjelper <config.json>

config.json: {"url": "http://192.168.1.215:8765", "token": "...", "data": "B:\\\\", "blender": "C:\\\\...\\\\blender.exe"}

Bildene lages lokalt og kopieres til serveren ett og ett når de er hele, så en avbrutt jobb aldri
etterlater et halvt bilde. Skript i .blend-filer kjøres ikke. Bruker bare standardbiblioteket.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

from app import PC_PROTOKOLL, __version__
from app.jobb import blender_kommando, bildefil, stier_til_blender, tolk_linje

log = logging.getLogger("hjelper")
JOBB_ID = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4,}_[a-z0-9-]{1,40}$")
VENT, PULS, UTEN_KONTAKT = 5, 5, 45
LAV_UTEN_VINDU = 0x00004000 | 0x08000000  # BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW


class Hjelper:
    def __init__(self, cfg: dict, blender: list[str] | None = None):
        self.url, self.token, self.data = cfg["url"].rstrip("/"), cfg["token"], cfg["data"]
        self.blender = blender or [cfg["blender"]]
        self.tillat_cpu = bool(cfg.get("tillat_cpu"))  # bare til prøver på maskiner uten skjermkort
        self.app_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
        self.stopp = threading.Event()
        self._melding = None

    def _kall(self, hva: str, **data) -> dict:
        req = urllib.request.Request(f"{self.url}/pc/{hva}", json.dumps(data).encode(), {
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as svar:
            return json.load(svar)

    def blender_versjon(self) -> str:
        ut = subprocess.run([*self.blender, "--factory-startup", "--version"], capture_output=True, text=True, timeout=120,
                            **_uten_vindu()).stdout
        return next((l.strip() for l in ut.splitlines() if l.startswith("Blender")), "ukjent")

    def _si(self, melding: str | None) -> None:
        if melding != self._melding:  # samme melding logges bare én gang
            self._melding = melding
            if melding:
                log.warning(melding)

    def kjor_alltid(self) -> None:
        versjon, sjekket = "", 0.0
        while not self.stopp.is_set():
            try:
                if not versjon or (self._melding and time.time() - sjekket > 300):  # Blender kan være oppdatert
                    ny, sjekket = self.blender_versjon(), time.time()
                    if ny != versjon:
                        log.info("Hjelperen %s er klar med %s", __version__, ny)
                    versjon = ny
                if not os.path.isdir(os.path.join(self.data, "render")):  # stasjonen er ikke koblet til ennå
                    self._si(f"Når ikke {self.data}. Venter med å hente jobber.")
                    self.stopp.wait(VENT)
                    continue
                svar = self._kall("hent", protokoll=PC_PROTOKOLL, blender=versjon)
                self._si(svar.get("melding"))
                if svar.get("jobb"):
                    self.en_jobb(svar["jobb"])
                    continue
            except (OSError, ValueError) as feil:
                self._si(f"Får ikke kontakt med serveren eller Blender: {feil}")
            except Exception:  # noqa: BLE001
                log.exception("Uventet feil")
            self.stopp.wait(VENT)

    def en_jobb(self, jobb: dict) -> None:
        jid = jobb["jobb_id"]
        if not JOBB_ID.match(jid):
            raise ValueError(f"Ugyldig jobb_id fra serveren: {jid!r}")
        log.info("Starter %s", jid)
        lokal = tempfile.mkdtemp(prefix="render-").replace("\\", "/")
        try:
            resultat = self._render(jobb, os.path.join(self.data, "render", jid).replace("\\", "/"), lokal)
        except Exception as feil:  # noqa: BLE001
            log.exception("Jobb %s feilet", jid)
            resultat = {"ok": False, "feil": repr(feil)}
        finally:
            shutil.rmtree(lokal, ignore_errors=True)
        if resultat is None:
            log.info("Ga fra meg %s", jid)
            return
        log.info("Ferdig med %s: %s", jid, resultat)
        for forsok in range(3):
            try:
                self._kall("ferdig", jobb_id=jid, **resultat)
                return
            except OSError as feil:
                log.warning("Klarte ikke å melde fra om %s: %s", jid, feil)
                self.stopp.wait(5)

    def _render(self, jobb: dict, mappe: str, lokal: str) -> dict | None:
        """Resultatet, eller None når jobben skal slippes."""
        jid, fmt, bilder = jobb["jobb_id"], jobb["format"], jobb["bilder"]
        if not os.path.isfile(f"{mappe}/kilde/scene.blend"):
            return {"ok": False, "feil": f"PC-en når ikke {mappe}. Er stasjonen koblet til?"}
        os.makedirs(f"{lokal}/bilder")
        kopiert = set(jobb["ferdige"])
        for nr in kopiert:  # tomme plassholdere: Blender hopper over bilder som finnes
            open(bildefil(lokal, nr, fmt), "wb").close()
        kommando = blender_kommando(self.blender, self.app_dir, mappe, fmt, bilder)
        kommando[kommando.index("-o") + 1] = f"{lokal}/bilder/bilde_####"
        miljo = {k: v for k, v in os.environ.items() if "TOKEN" not in k.upper()}
        miljo.update(RENDER_JOBB=f"{mappe}/jobb.json", ALLOW_CPU=str(self.tillat_cpu).lower(), PYTHONIOENCODING="utf-8",
                     RENDER_STIER=stier_til_blender(self.data, **jobb["stier"]))
        prosess = subprocess.Popen(kommando, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   text=True, encoding="utf-8", errors="replace", bufsize=1, env=miljo, **_uten_vindu())
        linjer: queue.Queue = queue.Queue()
        threading.Thread(target=_les, args=(prosess, linjer), daemon=True).start()
        start = sist_bilde = sist_kontakt = time.time()
        sist_puls, bilde, feil, nye, slipp, hale = 0.0, None, None, 0, False, []
        try:
            while True:
                try:
                    linje = linjer.get(timeout=1)
                except queue.Empty:
                    linje = ""
                if linje is None:
                    break
                if linje.strip():
                    hale = (hale + [linje.strip()])[-5:]
                    art, verdi = tolk_linje(linje.strip()) or (None, None)
                    if art == "bilde":
                        bilde = verdi
                    elif art == "feil":
                        feil = verdi
                    elif art == "lagret":
                        nye, sist_bilde = nye + self._kopier(lokal, mappe, fmt, bilder, kopiert), time.time()
                naa = time.time()
                if naa - sist_bilde > jobb["maks_bildeminutter"] * 60:
                    return {"ok": False, "feil": f"Ingen nye bilder på {jobb['maks_bildeminutter']:g} min."}
                if naa - sist_puls >= PULS:
                    sist_puls = naa
                    try:
                        svar = self._kall("puls", jobb_id=jid, bilde=bilde, sek_per_bilde=(sist_bilde - start) / nye if nye else None)
                        sist_kontakt = naa
                        slipp = not svar.get("fortsett")
                        if slipp:
                            log.info(svar.get("grunn"))
                    except OSError:
                        slipp = naa - sist_kontakt > UTEN_KONTAKT  # serveren har da gitt opp PC-en
                if slipp or self.stopp.is_set():
                    return None
            kode = prosess.wait()
        finally:
            _drep(prosess)
        self._kopier(lokal, mappe, fmt, bilder, kopiert)
        if kode == 0 and not set(bilder) - kopiert:
            return {"ok": True, "feil": ""}
        return {"ok": False, "feil": feil or f"Blender stoppet med kode {kode}. " + " | ".join(hale)}

    @staticmethod
    def _kopier(lokal: str, mappe: str, fmt: str, bilder: list[int], kopiert: set[int]) -> int:
        nye = 0
        for nr in bilder:
            kilde, maal = bildefil(lokal, nr, fmt), bildefil(mappe, nr, fmt)
            if nr in kopiert or not os.path.exists(kilde):
                continue
            tmp = f"{maal}.pc-tmp"
            shutil.copyfile(kilde, tmp)
            os.replace(tmp, maal)
            kopiert.add(nr)
            nye += 1
        return nye


def _uten_vindu() -> dict:
    return {"creationflags": LAV_UTEN_VINDU} if os.name == "nt" else {}


def _les(prosess: subprocess.Popen, linjer: queue.Queue) -> None:
    for linje in prosess.stdout:
        linjer.put(linje)
    linjer.put(None)


def _drep(prosess: subprocess.Popen) -> None:
    if prosess.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(prosess.pid)], capture_output=True, **_uten_vindu())
        else:
            prosess.kill()
        prosess.wait(20)


def main() -> None:
    sti = sys.argv[1]
    logg = logging.handlers.RotatingFileHandler(os.path.join(os.path.dirname(os.path.abspath(sti)), "hjelper.log"),
                                                maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logg])
    with open(sti, encoding="utf-8-sig") as f:
        cfg = json.load(f)
    laas = socket.socket()  # bare én hjelper om gangen
    try:
        laas.bind(("127.0.0.1", 48765))
    except OSError:
        log.warning("En annen hjelper kjører allerede")
        return
    try:
        Hjelper(cfg).kjor_alltid()
    except Exception:
        log.exception("Hjelperen stoppet")
        raise


if __name__ == "__main__":
    main()
