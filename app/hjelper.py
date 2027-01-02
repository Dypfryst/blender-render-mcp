"""PC-en som hjelper: henter renderjobber fra samme kø som serveren når den er på og ikke i spilletiden.

PC-en spør serveren, aldri omvendt. Er PC-en av, tar serveren alt. Forsvinner den midt i en jobb,
går jobben tilbake i køen, og bildene som er ferdige, beholdes. Feiler en jobb på PC-en, prøver serveren den.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Callable

from . import PC_PROTOKOLL
from .config import Config
from .jobb import ferdige_bilder, skriv_jobb_json, tid
from .ko import Ko

log = logging.getLogger(__name__)

SETT_SEK = 15  # PC-en spør hvert femte sekund
TAPT_SEK = 60  # så lenge uten livstegn før jobben går tilbake i køen
PAUSE_ETTER_FEIL = 600
TUNG_MB = 500  # så mye å lese over nettet gjør PC-en treg i gang. Målt 02.01.2027: 1,5 GB tok tre minutter, mot ti sekunder på serveren
MANGLER_FILER = "Mangler på denne maskinen"  # fra forbered.py
_TIDSROM = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def les_tidsrom(tekst: str) -> tuple[int, int] | None:
    """'19:00-23:00' → minutter etter midnatt. Tom tekst = aldri stengt."""
    if not tekst.strip():
        return None
    m = _TIDSROM.match(tekst)
    t1, m1, t2, m2 = map(int, m.groups()) if m else (99, 0, 0, 0)
    if t1 > 23 or t2 > 24 or m1 > 59 or m2 > 59:
        raise ValueError(f"Ugyldig PC_STENGT «{tekst}». Skriv for eksempel 19:00-23:00.")
    return t1 * 60 + m1, t2 * 60 + m2


class Hjelper(threading.Thread):
    def __init__(self, cfg: Config, ko: Ko, blender_versjon: Callable[[], str], avslutt: Callable[[dict], None],
                 vekk: Callable[[], None], klokke: Callable[[], float] = time.time):
        super().__init__(name="pc-hjelper", daemon=True)
        self.cfg, self.ko, self.klokke = cfg, ko, klokke
        self.blender_versjon, self.avslutt, self.vekk = blender_versjon, avslutt, vekk
        self.stengt = les_tidsrom(cfg.pc_stengt)
        self.stopp_alt = threading.Event()
        self._las = threading.Lock()
        self._sett = 0.0       # sist PC-en ba om arbeid uten å ha noe å gjøre
        self._pause_til = 0.0
        self._livstegn = 0.0   # sist PC-en svarte, også mens den arbeider
        self._puls: dict[str, float] = {}
        self._melding = ""
        self._beskjed = self._les_beskjed()  # brukerens beskjed om PC-en, gjelder alle trådene
        self._avslutter: set[str] = set()  # bildene er ferdige, og serveren lager video og kontaktark

    # --- Hva PC-en kan ta --------------------------------------------------------------

    @property
    def _beskjed_fil(self) -> str:
        return os.path.join(self.cfg.config_dir, "pc_beskjed.json")

    def _les_beskjed(self) -> dict:
        try:
            with open(self._beskjed_fil, encoding="utf-8") as f:
                b = json.load(f)
            return {"valg": str(b["valg"]), "til": float(b["til"])}
        except (OSError, ValueError, KeyError, TypeError):
            return {"valg": "vanlig", "til": 0.0}

    def beskjed(self, valg: str, timer: float) -> dict:
        """hold_fri: ingen jobber på PC-en. ledig: PC-en brukes også i spilletiden. vanlig: bare klokka gjelder."""
        self._beskjed = {"valg": valg, "til": self.klokke() + timer * 3600 if valg != "vanlig" else 0.0}
        tmp = f"{self._beskjed_fil}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._beskjed, f)
        os.replace(tmp, self._beskjed_fil)
        self.vekk()
        return self.helse()

    def aapen(self) -> bool:
        if self.klokke() < self._beskjed["til"]:
            return self._beskjed["valg"] == "ledig"
        if self.stengt is None:
            return True
        t = time.localtime(self.klokke())
        naa, (fra, til) = t.tm_hour * 60 + t.tm_min, self.stengt
        return not (fra <= naa < til if fra <= til else naa >= fra or naa < til)

    def godtar(self, jobb: dict) -> bool:
        return self.aapen() and not jobb["info"].get("pc_feil") and self.klokke() >= self._pause_til

    def tar(self, jobb: dict) -> bool:
        """Sant når PC-en står ledig og henter jobben selv om noen sekunder. Da lar serveren den ligge."""
        if jobb["info"].get("trenger_pc"):  # får ikke plass på serveren: vent på PC-en så lenge den er på
            return self.kan_avlaste(jobb)
        return not self._tung(jobb) and self.klokke() - self._sett < SETT_SEK and self.godtar(jobb)

    @staticmethod
    def _tung(jobb: dict) -> bool:
        return (jobb["info"].get("mb_aa_aapne") or 0) > TUNG_MB

    def kan_avlaste(self, jobb: dict) -> bool:
        return self.klokke() - self._livstegn < TAPT_SEK and self.godtar(jobb)

    # --- Kall fra PC-en -----------------------------------------------------------------

    def hent(self, protokoll: int, blender: str) -> dict:
        for navn, pc, server in (("hjelperen", protokoll, PC_PROTOKOLL), ("Blender", blender, self.blender_versjon())):
            if pc != server:
                self._sett, self._melding = 0.0, f"PC-en har {navn} {pc}, serveren har {server}. Oppdater PC-en."
                return {"jobb": None, "melding": self._melding}
        self._melding, self._livstegn = "", self.klokke()
        for gammel in self._paa_pc_naa():  # spør PC-en om arbeid, har den ingen jobb. Da ble den startet på nytt
            self._slipp(gammel, "PC-en startet på nytt midt i jobben.")
        # Tunge scener går raskest på serveren, så PC-en tar dem bare når serveren er opptatt eller mangler minne
        opptatt = any(j["tilstand"] == "kjører" and j["maskin"] == "server" for j in self.ko.aktive())
        with self._las:
            jobb = self.ko.neste(maskin="pc", passer=lambda j: self.godtar(j) and (opptatt or not self._tung(j) or j["info"].get("trenger_pc", False)), samtidig=2 + len(self._avslutter))
            self._sett = self.klokke() if jobb is None else 0.0
            if jobb is None:
                return {"jobb": None}
            self._puls[jobb["jobb_id"]] = self.klokke()
        skriv_jobb_json(self.ko.hent(jobb["jobb_id"]))
        log.info("PC-en tok jobb %s", jobb["jobb_id"])
        self.vekk()  # PC-en er opptatt, så serveren kan ta den neste
        fmt = jobb["innstillinger"]["format"]
        return {"jobb": {"jobb_id": jobb["jobb_id"], "format": fmt, "bilder": jobb["bilder"],
                         "ferdige": ferdige_bilder(jobb["mappe"], jobb["bilder"], fmt),
                         "maks_bildeminutter": self.cfg.max_frame_minutes,
                         "stier": {"data_dir": self.cfg.data_dir, "win_prefix": self.cfg.win_prefix, "unc_prefix": self.cfg.unc_prefix}}}

    def _paa_pc_naa(self) -> list[str]:
        return [j["jobb_id"] for j in self.ko.aktive()
                if j["tilstand"] == "kjører" and j["maskin"] == "pc" and j["jobb_id"] not in self._avslutter]

    def _paa_pc(self, jobb_id: str) -> dict | None:
        jobb = self.ko.hent(jobb_id)
        return jobb if jobb and jobb["tilstand"] == "kjører" and jobb["maskin"] == "pc" else None

    def puls(self, jobb_id: str, bilde: int | None, sek_per_bilde: float | None) -> dict:
        jobb = self._paa_pc(jobb_id)
        if jobb is None:
            return {"fortsett": False, "grunn": "Jobben er avbrutt eller flyttet."}
        if time.time() - (jobb["startet"] or time.time()) > self.cfg.max_job_hours * 3600:
            self._puls.pop(jobb_id, None)
            self.ko.avslutt(jobb_id, "feilet", f"Jobben gikk lenger enn MAX_JOB_HOURS ({self.cfg.max_job_hours:g} t) og ble stoppet.")
            return {"fortsett": False, "grunn": "MAX_JOB_HOURS"}
        if not self.aapen():
            self._slipp(jobb_id, "PC-en er holdt av til annet nå. Serveren fortsetter.")
            return {"fortsett": False, "grunn": "PC-en skal være fri nå."}
        self._puls[jobb_id] = self._livstegn = self.klokke()
        self.ko.oppdater(jobb_id, gjeldende_bilde=bilde, sek_per_bilde=sek_per_bilde,
                         bilder_ferdig=len(ferdige_bilder(jobb["mappe"], jobb["bilder"], jobb["innstillinger"]["format"])))
        return {"fortsett": True}

    def ferdig(self, jobb_id: str, ok: bool, feil: str) -> dict:
        jobb = self._paa_pc(jobb_id)
        if jobb is None:
            return {"mottatt": False}
        self._livstegn = self.klokke()
        mangler = len(jobb["bilder"]) - len(ferdige_bilder(jobb["mappe"], jobb["bilder"], jobb["innstillinger"]["format"]))
        if ok and not mangler:
            with self._las:
                if jobb_id in self._avslutter:
                    return {"mottatt": True}
                self._avslutter.add(jobb_id)
            self.ko.oppdater(jobb_id, bilder_ferdig=len(jobb["bilder"]))
            threading.Thread(target=self._avslutt, args=(jobb_id,), daemon=True).start()
            return {"mottatt": True}
        feil = (feil or f"{mangler} bilder mangler")[:500]
        if not feil.startswith(MANGLER_FILER):  # gjelder bare denne scenen, så PC-en kan ta neste jobb
            self._pause_til = self.klokke() + PAUSE_ETTER_FEIL
        self._slipp(jobb_id, f"Feilet på PC-en, så serveren prøver: {feil}", feil)
        return {"mottatt": True}

    def _avslutt(self, jobb_id: str) -> None:
        try:
            self.avslutt(self.ko.hent(jobb_id))
        except Exception as feil:  # noqa: BLE001
            log.exception("Klarte ikke å avslutte %s", jobb_id)
            self.ko.avslutt(jobb_id, "feilet", f"Bildene er ferdige, men avslutningen feilet: {feil!r}")
        finally:
            self._puls.pop(jobb_id, None)
            self._avslutter.discard(jobb_id)

    # --- Opprydding ---------------------------------------------------------------------

    def _slipp(self, jobb_id: str, melding: str, feil: str | None = None) -> None:
        self._puls.pop(jobb_id, None)
        if self.ko.slipp_fra_pc(jobb_id, melding, feil):
            log.info("Jobb %s: %s", jobb_id, melding)
            self.vekk()

    def rydd(self) -> None:
        for jid in self._paa_pc_naa():
            # Etter en omstart er pulsen ukjent. Da får PC-en et nytt minutt på å melde seg
            if self.klokke() - self._puls.setdefault(jid, self.klokke()) > TAPT_SEK:
                self._slipp(jid, "Mistet kontakten med PC-en. Serveren fortsetter.")

    def run(self) -> None:
        while not self.stopp_alt.wait(5):
            try:
                self.rydd()
            except Exception:  # noqa: BLE001
                log.exception("Uventet feil i pc-hjelperen")

    def helse(self) -> dict:
        kjorer = next(iter(self._paa_pc_naa()), None)
        tilstand = ("arbeider" if kjorer else "ledig" if self.klokke() - self._sett < SETT_SEK else "ikke tilkoblet")
        svar = {"tilstand": tilstand, "kjorer": kjorer, "brukes_naa": self.aapen(), "spilletid": self.cfg.pc_stengt or "ingen"}
        if self.klokke() < self._beskjed["til"]:
            svar["beskjed"] = f"{self._beskjed['valg']} til {tid(self._beskjed['til'])}"
        if self._melding:
            svar["advarsel"] = self._melding
        return svar
