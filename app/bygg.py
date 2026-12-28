"""Bygge-jobber: kjører et Python-skript i Blender på serveren, låst til én prosjektmappe.

Egen kø og egen tråd ved siden av renderkøen, fordi bygging bare bruker prosessoren.
Kommer det en feil, eller starter tjenesten på nytt, kjøres jobben ikke om igjen av seg selv.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from . import media, sperre
from .config import Config
from .jobb import siste_linjer, skriv_jobb_json, tid
from .ko import AVSLUTTET, Ko
from .stier import UgyldigSti, begge, sjekk_under_data, til_linux

log = logging.getLogger(__name__)

PREFIKS = "bygg-"
MAKS_SKRIPT = 1_000_000
MAKS_LOGG = 20_000_000
MAKS_RESULTAT = 60_000
SYSTEMMAPPER = ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt", "/proc", "/sys/devices/system",
                "/dev/urandom", "/dev/random", "/dev/zero"]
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
        self._prosess: subprocess.Popen | None = None
        self._jobb_id: str | None = None
        self._avbryt = False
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
        if not self.cfg.bygg_uten_sperre and sperre.abi() < sperre.MINSTE_ABI:
            raise ByggAvvist("Serveren kan ikke låse byggeskript til én mappe, fordi Landlock mangler eller er slått av. "
                             "Bygging er derfor av. Bygg på PC-en, og si fra til Håkon.")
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
        for under in ("ut", "tmp"):
            os.makedirs(f"{mappe}/{under}", exist_ok=True)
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
                if self._jobb_id == jid:
                    self._avbryt = True
                    if self._prosess is not None:
                        _drep(self._prosess)
        return {"jobb_id": jid, "tilstand": self.ko.hent(jid)["tilstand"],
                "melding": "Filer skriptet rakk å lagre i prosjektet, blir liggende."}

    def helse(self) -> dict:
        versjon = sperre.abi()
        ok = versjon >= sperre.MINSTE_ABI
        tekst = "på" if ok else "mangler"
        if ok and hasattr(os, "geteuid") and os.geteuid() == 0:
            tekst = "på, men svakere fordi tjenesten kjører som root. Sett PUID til 99."
        return {"klar": ok or self.cfg.bygg_uten_sperre, "sperre": tekst, "landlock_abi": versjon,
                "kjorer": self._jobb_id, "i_koen": len(self.ko.ventende())}

    # --- Kjøring ------------------------------------------------------------------------

    def start(self) -> None:
        for jid in self.ko.feil_etter_omstart("Tjenesten startet på nytt mens skriptet kjørte. Se hva som ble lagret, og send jobben på nytt."):
            log.info("Bygge-jobb %s ble stoppet av omstart", jid)
        super().start()

    def stopp(self) -> None:
        self.stopp_alt.set()
        self.vekk.set()

    def run(self) -> None:
        while not self.stopp_alt.is_set():
            jobb = None
            try:
                jobb = self.ko.neste()
                if jobb is None:
                    self.vekk.wait(5)
                    self.vekk.clear()
                    continue
                self._kjor(jobb)
            except Exception as feil:  # noqa: BLE001
                log.exception("Uventet feil i byggeprosessen")
                if jobb:
                    self.ko.avslutt(jobb["jobb_id"], "feilet", f"Uventet feil: {feil!r}")
                else:
                    time.sleep(5)
            finally:
                with self._las:
                    self._jobb_id, self._prosess, self._avbryt = None, None, False
                with self._ferdig:
                    self._ferdig.notify_all()

    def _kommando(self, jobb: dict) -> tuple[list[str], dict[str, str]]:
        inn, mappe = jobb["innstillinger"], jobb["mappe"]
        app = self.cfg.app_dir.replace("\\", "/")
        blender = [*self.blender, "-b", *([inn["blend_fil"]] if inn["blend_fil"] else []), "--factory-startup",
                   "--disable-autoexec", "--python-exit-code", "2", "--python", f"{app}/kjor_bygg.py"]
        # Miljøet bygges fra bunnen, så MCP_TOKEN og de andre innstillingene ikke følger med
        miljo = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "TZ": os.environ.get("TZ", ""),
            "HOME": f"{mappe}/tmp", "TMPDIR": f"{mappe}/tmp", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "BYGG_PROSJEKT": inn["prosjekt"], "BYGG_PROSJEKTER": self.cfg.prosjekter_dir,
            "BYGG_UT": f"{mappe}/ut", "BYGG_LAGRE_SOM": inn["lagre_som"], "BYGG_ARG": json.dumps(inn["argumenter"]),
            "BYGG_SKRIPT": f"{mappe}/skript.py" if inn["skript"] == "skript.py" else inn["skript"],
            "BYGG_DATA": self.cfg.data_dir, "BYGG_WIN": self.cfg.win_prefix, "BYGG_UNC": self.cfg.unc_prefix,
        }
        if self.cfg.bygg_uten_sperre:
            return blender, miljo
        programmer = {os.path.dirname(os.path.realpath(shutil.which(d) or d)) for d in self.blender}
        oppsett = {
            "les": [*SYSTEMMAPPER, app, sys.prefix, sys.base_prefix, *sorted(programmer), self.cfg.prosjekter_dir,
                    f"{mappe}/skript.py"],
            "skriv": [inn["prosjekt"], f"{mappe}/ut", f"{mappe}/tmp", "/dev/null", "/dev/shm"],
        }
        with open(f"{mappe}/sperre.json", "w", encoding="utf-8") as f:
            json.dump(oppsett, f, ensure_ascii=False, indent=1)
        return [sys.executable, "-I", f"{app}/sperre.py", f"{mappe}/sperre.json", *blender], miljo

    def _kjor(self, jobb: dict) -> None:
        jid, mappe, inn = jobb["jobb_id"], jobb["mappe"], jobb["innstillinger"]
        with self._las:
            self._jobb_id, self._avbryt = jid, False
        skriv_jobb_json(self.ko.hent(jid))
        start = time.time()
        kommando, miljo = self._kommando(jobb)
        tilstand = {"feil": None}
        with open(f"{mappe}/logg.txt", "a", encoding="utf-8") as logg:
            logg.write(f"[{tid(start)}] Starter bygge-jobb {jid}\n")
            logg.flush()
            prosess = subprocess.Popen(kommando, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                       text=True, encoding="utf-8", errors="replace", bufsize=1, env=miljo,
                                       cwd=inn["prosjekt"], start_new_session=True)
            with self._las:
                self._prosess = prosess
                if self._avbryt or self.ko.hent(jid)["tilstand"] == "avbrutt":
                    self._avbryt = True
                    _drep(prosess)
            leser = threading.Thread(target=_les_logg, args=(prosess, logg, tilstand), daemon=True)
            leser.start()
            stoppet = None
            while True:
                try:
                    prosess.wait(0.25)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.time() - start > inn["maks_minutter"] * 60:
                    stoppet = f"Skriptet gikk lenger enn {inn['maks_minutter']:g} min og ble stoppet."
                elif (gb := _minne_gb(prosess.pid)) > self.cfg.max_build_gb:
                    stoppet = f"Skriptet brukte {gb:.0f} GB minne, over grensen på {self.cfg.max_build_gb:g} GB (MAX_BUILD_GB)."
                if stoppet:
                    _drep(prosess)
                    prosess.wait()
                    break
            _drep_gruppe(prosess.pid)  # underprosesser skriptet kan ha latt ligge
            leser.join(10)
            brukt = time.time() - start
            if leser.is_alive():  # noe holder utskriften åpen; loggen lukkes likevel
                log.warning("Jobb %s: en underprosess lever fortsatt", jid)
            logg.write(f"[{tid(time.time())}] Avsluttet med kode {prosess.returncode} etter {brukt:.1f} s\n")

        shutil.rmtree(f"{mappe}/tmp", ignore_errors=True)
        self.ko.oppdater(jid, info={"endrede_filer": self._endrede(inn["prosjekt"], start)})
        if self._avbryt:
            self.ko.avslutt(jid, "avbrutt", "Avbrutt etter ønske.")
        elif stoppet or prosess.returncode:
            self.ko.avslutt(jid, "feilet", stoppet or tilstand["feil"] or
                            f"Blender stoppet med feilkode {prosess.returncode}. Se loggradene.")
        else:
            self.ko.avslutt(jid, "ferdig")
        skriv_jobb_json(self.ko.hent(jid))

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


def _les_logg(prosess: subprocess.Popen, logg, tilstand: dict) -> None:
    skrevet = 0
    try:
        while linje := prosess.stdout.readline(10_000):
            for merke in ("BYGG-FEIL:", "SPERRE-FEIL:"):
                if linje.startswith(merke):
                    tilstand["feil"] = linje[len(merke):].strip()[:1000]
            if skrevet < MAKS_LOGG:
                skrevet += len(linje)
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


def _drep_gruppe(pid: int) -> None:
    import signal
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _drep(prosess: subprocess.Popen) -> None:
    if prosess.poll() is None:
        _drep_gruppe(prosess.pid)
