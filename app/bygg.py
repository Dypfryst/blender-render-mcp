"""Bygge-jobber: kjører et Python-skript i Blender på serveren, låst til én prosjektmappe.

Egen kø ved siden av renderkøen, fordi bygging bare bruker prosessoren. Jobber i ulike prosjekter kan
kjøre samtidig i byggecontaineren (BUILD_JOBS). To jobber i samme prosjekt kjører alltid etter hverandre.
Kommer det en feil, eller starter tjenesten på nytt, kjøres jobben ikke om igjen av seg selv.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time

from . import __version__, bytte, media, sperre
from .config import Config
from .jobb import siste_linjer, skriv_jobb_json, tid
from .kjoring import MAKS_LOGG, kjor
from .ko import AVSLUTTET, Ko
from .stier import UgyldigSti, begge, sjekk_under_data, til_linux

log = logging.getLogger(__name__)

PREFIKS = "bygg-"
MAKS_SKRIPT = 1_000_000
MAKS_UT = 300_000_000
PULS_SEK = 20
INGEN_LAAS = ("Bygging er av. Byggecontaineren blender-bygg kjører ikke, og kjernen på serveren mangler Landlock, så "
              "skriptet kan ikke låses inne. Start blender-bygg, eller bygg på PC-en.")
MAKS_RESULTAT = 60_000
_PROSJEKTNAVN = re.compile(r"^[A-Za-z0-9ÆØÅæøå][A-Za-z0-9ÆØÅæøå ._-]{0,79}$")


class ByggAvvist(Exception):
    pass


class Byggtjeneste(threading.Thread):
    def __init__(self, cfg: Config, blender: list[str] | None = None):
        super().__init__(name="byggeprosess", daemon=True)
        self.cfg = cfg
        self.blender = blender or [cfg.blender_bin]
        self.ko = Ko(cfg.bygg_db, prefiks=PREFIKS)
        self.vekk = threading.Event()
        self.stopp_alt = threading.Event()
        self._las = threading.Lock()
        self._aktive: dict[str, bool] = {}  # jobbene som kjører, og om de er bedt om å stoppe
        self._ferdig = threading.Condition()

    # --- Mottak -------------------------------------------------------------------------

    def _prosjektmappe(self, prosjekt: str, nytt: bool) -> str:
        navn = prosjekt.strip()
        if not _PROSJEKTNAVN.match(navn) or navn.endswith((".", " ")):
            raise ByggAvvist(f"Ugyldig prosjekt «{prosjekt}». Bruk navnet på én mappe under prosjekter, uten sti.")
        rot = self.cfg.prosjekter_dir
        mappe = os.path.join(rot, navn).replace("\\", "/")
        if os.path.islink(mappe):
            raise ByggAvvist(f"{navn} er en lenke. Bruk den egentlige mappen.")
        if not os.path.isdir(mappe):
            finnes = sorted(n for n in os.listdir(rot) if os.path.isdir(os.path.join(rot, n))) if os.path.isdir(rot) else []
            if not nytt:
                raise ByggAvvist(f"Prosjektet «{navn}» finnes ikke. Sett nytt_prosjekt=true for å lage det. "
                                 f"Finnes: {', '.join(finnes) or 'ingen'}.")
            os.makedirs(mappe)
        return mappe

    def _fil_i(self, tekst: str, prosjektmappe: str, under: str, hva: str) -> str:
        """Relativ sti (fra prosjektmappen), Windows-sti eller /data-sti, som må ligge i «under»."""
        t = tekst.strip()
        absolutt = t.startswith(("/", "\\\\")) or t[1:2] == ":"
        try:
            linux = til_linux(t if absolutt else f"{prosjektmappe}/{t}", self.cfg.data_dir, self.cfg.win_prefix,
                              self.cfg.unc_prefix)
            sjekk_under_data(linux, under)
        except UgyldigSti as feil:
            raise ByggAvvist(f"{hva}: {feil}") from feil
        return linux

    def bygg(self, prosjekt: str, skript: str = "", skript_fil: str = "", blend_fil: str = "",
             argumenter: list[str] | None = None, navn: str = "", maks_minutter: float = 30,
             nytt_prosjekt: bool = False, vent_sekunder: float = 0) -> dict:
        if not skript.strip() and not skript_fil.strip():
            raise ByggAvvist("Send skriptet i skript, eller pek på et skript i prosjektet med skript_fil.")
        if len(skript.encode()) > MAKS_SKRIPT:
            raise ByggAvvist("Skriptet er over 1 MB. Legg data i egne filer.")
        if not 0 < maks_minutter <= self.cfg.max_build_minutes:
            raise ByggAvvist(f"maks_minutter må være mellom 1 og {self.cfg.max_build_minutes:g} (MAX_BUILD_MINUTES).")
        if self._modus() is None:
            raise ByggAvvist(INGEN_LAAS)
        ledig = shutil.disk_usage(self.cfg.data_dir).free / 1024**3
        if ledig < self.cfg.min_free_gb:
            raise ByggAvvist(f"Bare {ledig:.0f} GB ledig, minst {self.cfg.min_free_gb:g} GB kreves (MIN_FREE_GB).")

        prosjektmappe = self._prosjektmappe(prosjekt, nytt_prosjekt)
        lagre_som = blend = ""
        if skript_fil.strip():
            fil = self._fil_i(skript_fil, prosjektmappe, prosjektmappe if skript.strip() else self.cfg.prosjekter_dir, "skript_fil")
            if not fil.lower().endswith(".py"):
                raise ByggAvvist("skript_fil må slutte på .py.")
            if skript.strip():
                lagre_som = fil
            elif not os.path.isfile(fil):
                raise ByggAvvist(f"Fant ikke skriptet {skript_fil}.")
        if blend_fil.strip():
            blend = self._fil_i(blend_fil, prosjektmappe, self.cfg.prosjekter_dir, "blend_fil")
            if not blend.lower().endswith(".blend") or not os.path.isfile(blend):
                raise ByggAvvist(f"Fant ikke .blend-filen {blend_fil}.")

        inn = {"prosjekt": prosjektmappe, "blend_fil": blend, "lagre_som": lagre_som, "argumenter": argumenter or [],
               "maks_minutter": maks_minutter, "skript": "skript.py" if skript.strip() else fil}
        navn = (navn or (os.path.splitext(os.path.basename(fil))[0] if skript_fil.strip() else prosjekt)).strip()
        jobb = self.ko.ny_jobb(navn, inn["skript"], inn, "normal", self.cfg.bygg_dir)
        jid, mappe = jobb["jobb_id"], jobb["mappe"]
        os.makedirs(mappe, exist_ok=True)
        if skript.strip():
            with open(f"{mappe}/skript.py", "w", encoding="utf-8") as f:
                f.write(skript)
        self.ko.klar(jid, {}, [], [])
        skriv_jobb_json(self.ko.hent(jid))
        self.vekk.set()

        frist = time.time() + max(0.0, min(vent_sekunder, 45))
        with self._ferdig:
            while time.time() < frist and self.ko.hent(jid)["tilstand"] not in AVSLUTTET:
                self._ferdig.wait(max(0.05, min(1.0, frist - time.time())))
        return self.status(jid)

    # --- Oppslag ------------------------------------------------------------------------

    def _hent(self, jobb_id: str) -> dict:
        jobb = self.ko.hent(jobb_id.strip())
        if jobb is None:
            raise ByggAvvist(f"Fant ingen bygge-jobb med id «{jobb_id}». Bruk koen for å se jobbene.")
        return jobb

    def _stier(self, linux: str) -> dict:
        return begge(linux, self.cfg.data_dir, self.cfg.win_prefix)

    def status(self, jobb_id: str) -> dict:
        j = self._hent(jobb_id)
        svar = {"jobb_id": j["jobb_id"], "type": "bygg", "tilstand": j["tilstand"],
                "plass_i_koen": self.ko.plass(j["jobb_id"]), "startet": tid(j["startet"]), "ferdig": tid(j["ferdig"]),
                "sekunder": round((j["ferdig"] or time.time()) - j["startet"], 1) if j["startet"] else None,
                "jobbmappe": self._stier(j["mappe"])}
        if j["feilmelding"]:
            svar["feilmelding"] = j["feilmelding"]
        if j["tilstand"] in AVSLUTTET:
            svar.update(j["info"])
            resultat = _les_resultat(f"{j['mappe']}/ut/resultat.json")
            if resultat is not None:
                svar["resultat"] = resultat
        if j["tilstand"] != "venter":
            svar["siste_loggrader"] = siste_linjer(f"{j['mappe']}/logg.txt", 40)
        if j["tilstand"] in ("venter", "kjører"):
            svar["neste_steg"] = "Sjekk med status hvert 15.–30. sekund. Ikke send jobben på nytt."
        return svar

    def resultat(self, jobb_id: str) -> tuple[dict, list[str]]:
        j = self._hent(jobb_id)
        svar = self.status(jobb_id)
        bilder: list[str] = []
        ut = f"{j['mappe']}/ut"
        if j["tilstand"] in AVSLUTTET and os.path.isdir(ut):
            for navn in sorted(os.listdir(ut)):
                kilde = f"{ut}/{navn}"
                # Skriptet eier ut-mappen, så lenker følges ikke
                if len(bilder) == 4 or not navn.lower().endswith((".png", ".jpg", ".jpeg")) or not _vanlig_fil(kilde):
                    continue
                maal = f"{j['mappe']}/visning_{len(bilder) + 1}.jpg"
                try:
                    if not os.path.exists(maal):
                        media.forhandsvisning(kilde, maal)
                    bilder.append(maal)
                except Exception as feil:  # noqa: BLE001
                    svar.setdefault("advarsler", []).append(f"Klarte ikke å vise {navn}: {feil}")
        return svar, bilder

    def oversikt(self) -> dict:
        def kort(j: dict) -> dict:
            return {"jobb_id": j["jobb_id"], "navn": j["navn"], "tilstand": j["tilstand"],
                    "prosjekt": os.path.basename(j["innstillinger"]["prosjekt"]), "ferdig": tid(j["ferdig"])}
        return {"aktive": [kort(j) for j in self.ko.aktive()], "ventende": [kort(j) for j in self.ko.ventende()],
                "siste_ferdige": [kort(j) for j in self.ko.siste_avsluttede(5)]}

    def avbryt(self, jobb_id: str) -> dict:
        j = self._hent(jobb_id)
        jid = j["jobb_id"]
        if self.ko.avslutt(jid, "avbrutt", "Avbrutt etter ønske."):
            with self._las:
                if jid in self._aktive:
                    self._aktive[jid] = True
        return {"jobb_id": jid, "tilstand": self.ko.hent(jid)["tilstand"],
                "melding": "Filer skriptet rakk å lagre i prosjektet, blir liggende."}

    def helse(self) -> dict:
        puls, modus = self._puls(), self._modus()
        tekst = {"container": "egen container uten nett (kan endre alle prosjektene)", "landlock": "Landlock, ett prosjekt",
                 "uten_sperre": "ingen, BYGG_UTEN_SPERRE er på", None: "ingen, så bygging er av"}[modus]
        if modus == "landlock" and hasattr(os, "geteuid") and os.geteuid() == 0:
            tekst += ", men svakere fordi tjenesten kjører som root. Sett PUID til 99."
        svar = {"klar": modus is not None, "laas": tekst, "landlock_abi": sperre.abi(),
                "kjorer": list(self._aktive), "samtidig": self._plasser(), "i_koen": len(self.ko.ventende())}
        if puls:
            svar["byggecontainer"] = str(puls.get("versjon"))[:20]
            if puls.get("landlock"):
                svar["laas"] = "egen container uten nett, og Landlock til ett prosjekt"
            if puls.get("versjon") != __version__:
                svar["advarsel"] = f"Byggecontaineren har en annen versjon enn render-tjenesten ({__version__}). Oppdater begge."
        return svar

    # --- Kjøring ------------------------------------------------------------------------

    def start(self) -> None:
        for jid in self.ko.feil_etter_omstart("Tjenesten startet på nytt mens skriptet kjørte. Se hva som ble lagret, og send jobben på nytt."):
            log.info("Bygge-jobb %s ble stoppet av omstart", jid)
        for mappe in (self.cfg.bytte_inn, self.cfg.bytte_ut):
            os.makedirs(mappe, exist_ok=True)
        for navn in os.listdir(self.cfg.bytte_inn):  # rester fra før omstarten: containeren stopper dem
            bytte.fjern(f"{self.cfg.bytte_inn}/{navn}")
        super().start()

    def stopp(self) -> None:
        self.stopp_alt.set()
        self.vekk.set()

    def run(self) -> None:
        while not self.stopp_alt.is_set():
            try:
                jobb = self.ko.neste(samtidig=self._plasser())
                if jobb is None:
                    self.vekk.wait(5)
                    self.vekk.clear()
                    continue
                with self._las:
                    self._aktive[jobb["jobb_id"]] = False
                threading.Thread(target=self._en, args=(jobb,), name=jobb["jobb_id"], daemon=True).start()
            except Exception:  # noqa: BLE001
                log.exception("Uventet feil i byggeprosessen")
                time.sleep(5)

    def _plasser(self) -> int:
        """Uten byggecontaineren kjører én om gangen. Containeren sier selv hvor mange den tar."""
        try:
            return max(1, min(self.cfg.build_jobs, int((self._puls() or {}).get("plasser", 1))))
        except (TypeError, ValueError):
            return 1

    def _skal_avbrytes(self, jid: str) -> bool:
        return self._aktive.get(jid, False)

    def _en(self, jobb: dict) -> None:
        jid = jobb["jobb_id"]
        try:
            self._kjor(jobb)
        except Exception as feil:  # noqa: BLE001
            log.exception("Uventet feil i bygge-jobb %s", jid)
            self.ko.avslutt(jid, "feilet", f"Uventet feil: {feil!r}")
        finally:
            with self._las:
                self._aktive.pop(jid, None)
            with self._ferdig:
                self._ferdig.notify_all()
            self.vekk.set()

    def _kjor(self, jobb: dict) -> None:
        jid, mappe, inn = jobb["jobb_id"], jobb["mappe"], jobb["innstillinger"]
        if self.ko.hent(jid)["tilstand"] == "avbrutt":
            return
        skriv_jobb_json(self.ko.hent(jid))
        start = time.time()
        modus = self._modus()
        if modus is None:
            svar = {"ok": False, "avbrutt": False, "feil": INGEN_LAAS}
        elif modus == "container":
            svar = self._i_container(jid, mappe, inn)
        else:
            for under in ("ut", "tmp"):
                os.makedirs(f"{mappe}/{under}", exist_ok=True)
            skript = f"{mappe}/skript.py" if inn["skript"] == "skript.py" else inn["skript"]
            with open(f"{mappe}/logg.txt", "a", encoding="utf-8") as logg:
                logg.write(f"[{tid(start)}] Starter bygge-jobb {jid}\n")
                logg.flush()
                svar = kjor(self.cfg, self.blender, inn, mappe, skript, logg, modus == "landlock", lambda: self._skal_avbrytes(jid))
            shutil.rmtree(f"{mappe}/tmp", ignore_errors=True)
        self.ko.oppdater(jid, info={"endrede_filer": self._endrede(inn["prosjekt"], start)})
        if svar.get("avbrutt") or self._skal_avbrytes(jid):
            self.ko.avslutt(jid, "avbrutt", "Avbrutt etter ønske.")
        elif svar.get("ok") is True:
            self.ko.avslutt(jid, "ferdig")
        else:
            self.ko.avslutt(jid, "feilet", str(svar.get("feil") or "Ukjent feil. Se loggradene.")[:2000])
        skriv_jobb_json(self.ko.hent(jid))

    # --- Byggecontaineren ---------------------------------------------------------------

    def _puls(self) -> dict | None:
        puls = bytte.les_json(self.cfg.bytte_ut, bytte.PULS)
        try:
            return puls if puls and abs(time.time() - float(puls["tid"])) < PULS_SEK else None
        except (KeyError, TypeError, ValueError):
            return None

    def _modus(self) -> str | None:
        if self._puls():
            return "container"
        if sperre.abi() >= sperre.MINSTE_ABI:
            return "landlock"
        return "uten_sperre" if self.cfg.bygg_uten_sperre else None

    def _i_container(self, jid: str, mappe: str, inn: dict) -> dict:
        rot, jobbfil = self.cfg.bytte_ut, f"{self.cfg.bytte_inn}/{jid}.json"
        kode = None
        if inn["skript"] == "skript.py":
            with open(f"{mappe}/skript.py", encoding="utf-8") as f:
                kode = f.read()
        bytte.skriv_json(jobbfil, dict(inn, kode=kode))
        frist = time.time() + inn["maks_minutter"] * 60 + 60
        sist_puls = sist_logg = time.time()
        svar = None
        try:
            while svar is None:
                time.sleep(0.2)
                svar = bytte.les_json(rot, jid, "svar.json")
                naa = time.time()
                if self._puls():
                    sist_puls = naa
                if svar is None and self._skal_avbrytes(jid):
                    svar = {"ok": False, "avbrutt": True}
                    bytte.fjern(jobbfil)
                    stopp = naa + 10  # gi containeren tid til å stoppe skriptet
                    while time.time() < stopp and bytte.les_trygt(rot, jid, "svar.json", maks=1_000_000) is None:
                        time.sleep(0.2)
                elif svar is None and naa - sist_puls > PULS_SEK * 2:
                    svar = {"ok": False, "feil": "Byggecontaineren svarer ikke. Sjekk at den kjører."}
                elif svar is None and naa > frist:
                    svar = {"ok": False, "feil": "Byggecontaineren svarte ikke innen tidsgrensen."}
                if svar is not None or naa - sist_logg > 2:
                    sist_logg = naa
                    if (logg := bytte.les_trygt(rot, jid, "logg.txt", maks=MAKS_LOGG + 1_000_000)) is not None:
                        with open(f"{mappe}/logg.txt", "wb") as f:
                            f.write(logg)
        finally:
            bytte.fjern(jobbfil)
        igjen = MAKS_UT
        os.makedirs(f"{mappe}/ut", exist_ok=True)
        for navn in bytte.filnavn(rot, jid, "ut")[:200]:
            data = bytte.les_trygt(rot, jid, "ut", navn, maks=igjen)
            if data is not None:
                igjen -= len(data)
                with open(f"{mappe}/ut/{navn}", "wb") as f:
                    f.write(data)
        bytte.fjern_mappe(f"{rot}/{jid}")
        return svar

    def _endrede(self, mappe: str, siden: float, maks: int = 40) -> dict:
        filer = []
        for rot, _, navn in os.walk(mappe):
            for n in navn:
                sti = f"{rot}/{n}"
                try:
                    st = os.lstat(sti)
                except OSError:
                    continue
                if max(st.st_mtime, st.st_ctime) >= siden - 1:
                    filer.append(sti)
        filer.sort()
        return {"antall": len(filer), "filer": [self._stier(f)["windows"] for f in filer[:maks]]}


def _vanlig_fil(sti: str) -> bool:
    return os.path.isfile(sti) and not os.path.islink(sti)


def _les_resultat(sti: str):
    if not _vanlig_fil(sti):
        return None
    if os.path.getsize(sti) > MAKS_RESULTAT:
        return "Resultatet er for stort til å vises her. Det ligger i ut/resultat.json i jobbmappen."
    try:
        with open(sti, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
