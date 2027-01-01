"""Byggecontaineren: samme image som render-tjenesten, startet med «bygger».

Den har ikke nettverk, nøkkel eller skjermkort, og bare prosjektmappene montert. Det er containeren
som er låsen. Jobbene kommer som filer, se bytte.py. Har kjernen Landlock, brukes den i tillegg.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time

from . import __version__, bytte, sperre
from .config import Config
from .jobb import tid
from .kjoring import kjor

log = logging.getLogger("bygger")


class Bygger:
    def __init__(self, cfg: Config, blender: list[str] | None = None):
        self.cfg = cfg
        self.blender = blender or [cfg.blender_bin]
        self.inn, self.ut = cfg.bytte_inn, cfg.bytte_ut
        self.laas = not cfg.bygg_uten_sperre and sperre.abi() >= sperre.MINSTE_ABI
        self.stopp_alt = threading.Event()
        self.jobber: dict[str, float] = {}  # jobbene som kjører, eldste først, med minnebruk i GB
        self._las = threading.Lock()

    def _puls(self) -> None:
        while not self.stopp_alt.is_set():
            try:
                bytte.skriv_json(f"{self.ut}/{bytte.PULS}", {"tid": time.time(), "versjon": __version__, "jobber": list(self.jobber),
                                                             "plasser": self.cfg.build_jobs,
                                                             "landlock": self.laas})
            except OSError as feil:
                log.warning("Klarte ikke å skrive pulsen: %s", feil)
            self.stopp_alt.wait(2)

    def kjor_alltid(self) -> None:
        for jid in self._nye():  # var i gang da containeren stoppet: kjøres ikke om igjen
            if os.path.isdir(f"{self.ut}/{jid}"):
                self._svar(jid, {"ok": False, "feil": "Byggecontaineren startet på nytt mens skriptet kjørte. "
                                                      "Se hva som ble lagret, og send jobben på nytt."})
        threading.Thread(target=self._puls, daemon=True).start()
        while not self.stopp_alt.is_set():
            try:
                for jid in self._nye():
                    with self._las:
                        if jid in self.jobber or len(self.jobber) >= self.cfg.build_jobs:
                            continue
                        self.jobber[jid] = 0.0
                    threading.Thread(target=self._en, args=(jid,), daemon=True).start()
            except Exception:  # noqa: BLE001
                log.exception("Uventet feil")
            self.stopp_alt.wait(0.3)

    def _nye(self) -> list[str]:
        try:
            navn = sorted(n[:-5] for n in os.listdir(self.inn) if n.endswith(".json"))
        except OSError:
            return []
        return [n for n in navn if not os.path.exists(f"{self.ut}/{n}/svar.json")]

    def _svar(self, jid: str, svar: dict) -> None:
        os.makedirs(f"{self.ut}/{jid}", exist_ok=True)
        bytte.skriv_json(f"{self.ut}/{jid}/svar.json", svar)

    def _minne(self, jid: str, gb: float) -> str | None:
        """Blir det for mye til sammen, stoppes den nyeste jobben, så den eldste får gjøre seg ferdig."""
        with self._las:
            self.jobber[jid] = gb
            sum_, nyeste = sum(self.jobber.values()), list(self.jobber)[-1]
            if len(self.jobber) < 2 or sum_ <= self.cfg.max_build_total_gb or jid != nyeste:
                return None
        return (f"Bygge-jobbene brukte {sum_:.0f} GB minne til sammen, over grensen på {self.cfg.max_build_total_gb:g} GB "
                "(MAX_BUILD_TOTAL_GB). Den nyeste ble stoppet. Send den på nytt når den andre er ferdig.")

    def _en(self, jid: str) -> None:
        svar = None
        try:
            inn = bytte.les_json(self.inn, f"{jid}.json", maks=20_000_000)
            if inn is not None:
                svar = self._kjor(jid, inn)
        except Exception as feil:  # noqa: BLE001
            log.exception("Jobb %s feilet", jid)
            svar = {"ok": False, "avbrutt": False, "feil": f"Uventet feil i byggecontaineren: {feil!r}"}
        mappe = f"{self.ut}/{jid}"
        with self._las:  # ingen ny jobb kan starte mens alt stoppes
            if list(self.jobber) == [jid]:
                _drep_resten()
            bytte.fjern_mappe(f"{mappe}/tmp")
            try:
                if svar is not None:
                    self._svar(jid, svar)
            except OSError as feil:
                log.warning("Klarte ikke å svare på %s: %s", jid, feil)
            del self.jobber[jid]
        log.info("Ferdig med %s: %s", jid, svar)

    def _kjor(self, jid: str, inn: dict) -> dict:
        mappe = f"{self.ut}/{jid}"
        log.info("Starter %s", jid)
        for under in ("ut", "tmp"):
            os.makedirs(f"{mappe}/{under}", exist_ok=True)
        skript = inn["skript"]
        if inn.get("kode") is not None:
            skript = f"{mappe}/skript.py"
            with open(skript, "w", encoding="utf-8") as f:
                f.write(inn["kode"])
        with open(f"{mappe}/logg.txt", "w", encoding="utf-8") as logg:
            logg.write(f"[{tid(time.time())}] Starter bygge-jobb {jid}\n")
            logg.flush()
            return kjor(self.cfg, self.blender, inn, mappe, skript, logg, self.laas,
                        lambda: not os.path.exists(f"{self.inn}/{jid}.json"), lambda gb: self._minne(jid, gb))


def _drep_resten() -> None:
    """Som prosess 1 i containeren: stopper alt skriptet kan ha startet og sluppet løs."""
    if os.getpid() != 1:
        return
    try:
        os.kill(-1, signal.SIGKILL)
    except ProcessLookupError:
        pass
    frist = time.time() + 5
    while time.time() < frist:
        try:
            if os.waitpid(-1, os.WNOHANG)[0] == 0:
                time.sleep(0.05)
        except ChildProcessError:
            return


def aktive_nett(rot: str = "/sys/class/net") -> list[str]:
    """Nettverkskort som er slått på, utenom lo. Mappen har også filer (bonding_masters) og tunneler som er av."""
    aktive = []
    for navn in sorted(os.listdir(rot)) if os.path.isdir(rot) else []:
        try:
            with open(f"{rot}/{navn}/flags", encoding="ascii") as f:
                if navn != "lo" and int(f.read(), 16) & 1:
                    aktive.append(navn)
        except NotADirectoryError:
            continue
    return aktive


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    cfg = Config.fra_miljo()
    if os.environ.pop("MCP_TOKEN", None):
        log.error("Byggecontaineren skal ikke ha MCP_TOKEN. Fjern den fra malen.")
        sys.exit(1)
    sperre.skjul_prosess()
    for mappe in (cfg.prosjekter_dir, cfg.bytte_inn, cfg.bytte_ut):
        if not os.path.isdir(mappe):
            log.error("Mappen %s finnes ikke. Sjekk stiene i malen, og start render-tjenesten 0.3.1 først.", mappe)
            sys.exit(1)
    if not os.access(cfg.bytte_ut, os.W_OK):
        log.error("Kan ikke skrive i %s. Eieren skal være 99:100.", cfg.bytte_ut)
        sys.exit(1)
    for navn, hva in (("/config/ko.db", "oppsettet til render-tjenesten"), (os.path.join(cfg.data_dir, "backup"), "resten av delingen")):
        if os.path.exists(navn):
            log.error("Byggecontaineren har tilgang til %s (%s). Den skal bare ha prosjekter, inn og ut.", navn, hva)
            sys.exit(1)
    if nett := aktive_nett():
        log.error("Byggecontaineren har nettverk (%s). Sett Network til None i malen.", ", ".join(nett))
        sys.exit(1)
    bygger = Bygger(cfg)
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    log.info("Byggecontaineren %s er klar. Landlock i tillegg: %s", __version__, "ja" if bygger.laas else "nei")
    bygger.kjor_alltid()


if __name__ == "__main__":
    main()
