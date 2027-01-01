"""MCP-serveren: åtte verktøy over Streamable HTTP på /mcp, beskyttet med Bearer-nøkkel."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import sys
from typing import Annotated, Literal

import uvicorn
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import gpu, sperre
from .config import Config
from .ko import Ko
from .renderer import Renderprosess
from .tjeneste import Avvist, Tjeneste

log = logging.getLogger("render")

INSTRUKSJONER = """Bygging og rendering med Blender på Unraid-serveren (RTX 3080).
Bygg modeller og scener med bygg, som kjører et Python-skript i Blender på serveren.
Lagre .blend-filen på den delte disken (B:\\prosjekter\\<prosjekt>\\), send den med send_render,
følg med med status hvert 30.–60. sekund, og hent resultatet med resultat.
Jobber fra alle tråder deler én kø og rendres én om gangen. Korte jobber går foran lange.
Brukerens PC (RTX 5080) hjelper til når den er på. Sier han at han spiller eller trenger PC-en, bruk pc_bruk.
To bygge-jobber kan kjøre samtidig når de gjelder ulike prosjekter."""


class BearerNokkel:
    """ASGI-mellomvare: alle HTTP-kall må ha 'Authorization: Bearer <MCP_TOKEN>'."""

    def __init__(self, app, nokkel: str):
        self.app = app
        self.forventet = f"Bearer {nokkel}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            hode = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(hode, self.forventet):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body",
                            "body": json.dumps({"feil": "Mangler eller feil nøkkel (Authorization: Bearer <MCP_TOKEN>)."}).encode()})
                return
        await self.app(scope, receive, send)


class PcKall:
    """POST /pc/hent, /pc/puls og /pc/ferdig, med egen nøkkel. PC-ens nøkkel virker ikke mot /mcp, og omvendt."""

    def __init__(self, app, hjelper, nokkel: str):
        self.app, self.hjelper = app, hjelper
        self.forventet = f"Bearer {nokkel}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/pc/"):
            await self.app(scope, receive, send)
            return
        kode, svar = await self._svar(scope, receive)
        await send({"type": "http.response.start", "status": kode, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(svar, ensure_ascii=False).encode()})

    async def _svar(self, scope, receive) -> tuple[int, dict]:
        if not hmac.compare_digest(dict(scope.get("headers") or []).get(b"authorization", b""), self.forventet):
            return 401, {"feil": "Mangler eller feil nøkkel for PC-en."}
        if scope["method"] != "POST":
            return 405, {"feil": "Bare POST."}
        kropp, mer = b"", True
        while mer:
            del_ = await receive()
            kropp, mer = kropp + del_.get("body", b""), del_.get("more_body", False)
            if len(kropp) > 100_000:
                return 413, {"feil": "For stort kall."}
        h = self.hjelper
        try:
            d = json.loads(kropp)
            jid = str(d.get("jobb_id", ""))
            kall = {"/pc/hent": lambda: h.hent(d["protokoll"], str(d["blender"])),
                    "/pc/puls": lambda: h.puls(jid, d.get("bilde"), d.get("sek_per_bilde")),
                    "/pc/ferdig": lambda: h.ferdig(jid, d.get("ok") is True, str(d.get("feil") or ""))}.get(scope["path"])
            if kall is None:
                return 404, {"feil": "Ukjent kall."}
            return 200, await asyncio.to_thread(kall)
        except (ValueError, KeyError, AttributeError, TypeError) as feil:
            return 400, {"feil": f"Ugyldig kall: {feil!r}"}


def lag_mcp(tjeneste: Tjeneste) -> MCPServer:
    mcp = MCPServer("blender-render", instructions=INSTRUKSJONER)

    def kall(funksjon, *args, **kwargs):
        try:
            return funksjon(*args, **kwargs)
        except Avvist as feil:
            raise ToolError(str(feil)) from feil

    @mcp.tool(
        description=(
            "Kjører et Python-skript (bpy) i Blender på serveren for å bygge, endre, granske eller kontrollere 3D-filer. "
            "Trenger ikke Blender på PC-en. Skriptet kan lese alt under prosjekter, men skal bare skrive i prosjektet som er "
            "valgt (helse viser hvor strengt det er låst), og har verken nettverk eller skjermkort: bilder rendres med send_render etterpå. "
            "Nyttig i skriptet: «from byggmiljo import sti, lagre, PROSJEKT, UT». sti() oversetter B:\\-stier, og "
            "lagre('scene.blend') lagrer i prosjektet med relative stier. Bibliotekene ligger i "
            "/data/prosjekter/modellbibliotek og teksturbibliotek. Velg dem bare som prosjekt når noe skal legges til der. "
            "Sett variabelen resultat for å få data tilbake, og legg bilder i UT for å se dem med resultat. "
            "Små jobber: sett vent_sekunder til 30–45, så kommer svaret med en gang, og maks_minutter til 5 eller mindre, så går de foran lange jobber i køen. Ellers følges jobben med status."
        ),
        annotations=ToolAnnotations(destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    def bygg(
        prosjekt: Annotated[str, Field(description="Mappen under prosjekter som skriptet får skrive i, f.eks. oslo3d")],
        skript: Annotated[str, Field(description="Python-koden. Tom når skript_fil peker på et skript som finnes.")] = "",
        skript_fil: Annotated[str, Field(description="Skript i prosjektet, f.eks. skript/bygg_hus.py. Sendes også skript, lagres koden her først.")] = "",
        blend_fil: Annotated[str, Field(description=".blend-fil som åpnes først. Tom = Blenders standardscene.")] = "",
        argumenter: Annotated[list[str] | None, Field(description="Kommer i sys.argv[1:].")] = None,
        navn: Annotated[str, Field(description="Kort navn på jobben.")] = "",
        maks_minutter: Annotated[float, Field(description="Jobben stoppes etter så lang tid.", gt=0)] = 30,
        nytt_prosjekt: Annotated[bool, Field(description="Lag prosjektmappen hvis den ikke finnes.")] = False,
        vent_sekunder: Annotated[float, Field(description="Vent så lenge på resultatet før det svares.", ge=0, le=45)] = 0,
    ) -> dict:
        return kall(tjeneste.bygg, prosjekt=prosjekt, skript=skript, skript_fil=skript_fil, blend_fil=blend_fil,
                    argumenter=argumenter, navn=navn, maks_minutter=maks_minutter, nytt_prosjekt=nytt_prosjekt,
                    vent_sekunder=vent_sekunder)

    @mcp.tool(
        description=(
            "Sender en Blender-renderjobb til køen på render-serveren (RTX 3080). Returnerer straks med jobb_id; "
            "selve renderingen skjer i bakgrunnen. Ikke send samme jobb på nytt mens den ligger i kø eller kjører – "
            "følg den med status i stedet. Filen kopieres ved innsending, så senere endringer i originalen påvirker "
            "ikke jobben. Mangler teksturer eller andre filer, avvises jobben med en liste over hva som mangler."
        ),
        annotations=ToolAnnotations(destructiveHint=False, idempotentHint=False),
    )
    def send_render(
        blend_fil: Annotated[str, Field(description="Sti til .blend-filen, f.eks. B:\\prosjekter\\bil\\scene.blend eller /data/prosjekter/bil/scene.blend")],
        navn: Annotated[str, Field(description="Kort navn, brukes i mappenavnet. Tom = filnavnet.")] = "",
        motor: Annotated[Literal["CYCLES", "BLENDER_EEVEE", "fra_fil"], Field(description="Rendermotor. fra_fil bruker filens innstilling.")] = "fra_fil",
        bilder: Annotated[str, Field(description="\"1\" for ett bilde, \"1-250\" for en rute, tom for filens område.")] = "",
        opplosning_prosent: Annotated[int, Field(description="Oppløsning i prosent av filens oppløsning.", ge=1, le=1000)] = 100,
        samples: Annotated[int | None, Field(description="Antall samples. Tom = filens verdi.", ge=1)] = None,
        format: Annotated[Literal["PNG", "JPEG", "OPEN_EXR"], Field(description="Filformat for bildene.")] = "PNG",
        video: Annotated[bool, Field(description="Lag video.mp4 av bildene når animasjonen er ferdig (krever PNG eller JPEG).")] = False,
        prioritet: Annotated[Literal["normal", "haster"], Field(description="haster går foran normal i køen, men avbryter aldri en jobb som kjører.")] = "normal",
    ) -> dict:
        return kall(tjeneste.send_render, blend_fil, navn, motor, bilder, opplosning_prosent, samples, format, video, prioritet)

    @mcp.tool(
        description=(
            "Status for en render- eller bygge-jobb: tilstand (venter, forbereder, kjører, ferdig, feilet, avbrutt), plass i køen, "
            "bilde x av y, prosent og anslått ferdig. Ved feil følger de siste 30 loggradene. "
            "Det holder å sjekke hvert 30.–60. sekund."
        ),
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    def status(jobb_id: Annotated[str, Field(description="jobb_id fra send_render eller bygg")]) -> dict:
        return kall(tjeneste.status, jobb_id)

    @mcp.tool(
        description=(
            "Resultatet av en render- eller bygge-jobb (for bygg: loggen, endrede filer og opptil 4 bilder fra UT): filer (Windows- og Linux-stier), video, og forhåndsvisning som bilde i svaret "
            "(siste ferdige bilde, maks 1024 px), pluss kontaktark med opptil 9 bilder ved animasjon. Bruk forhåndsvisningen "
            "til å vurdere renderen før neste runde."
        ),
        annotations=ToolAnnotations(readOnlyHint=True),
        structured_output=False,
    )
    def resultat(jobb_id: Annotated[str, Field(description="jobb_id fra send_render eller bygg")]) -> list:
        svar, vedlegg = kall(tjeneste.resultat, jobb_id)
        innhold: list = [json.dumps(svar, ensure_ascii=False, indent=2)]
        for sti in vedlegg:
            with open(sti, "rb") as f:
                innhold.append(Image(data=f.read(), format="jpeg"))
        return innhold

    @mcp.tool(
        name="koen",
        description="Køen: aktive og ventende jobber fra alle tråder, pluss de 10 siste ferdige, og bygge-jobbene.",
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    def koen() -> dict:
        return kall(tjeneste.koen)

    @mcp.tool(
        description="Avbryter en render- eller bygge-jobb. Stopper Blender hvis jobben kjører; ferdige bilder blir liggende.",
        annotations=ToolAnnotations(destructiveHint=True, idempotentHint=True),
    )
    def avbryt(jobb_id: Annotated[str, Field(description="jobb_id fra send_render eller bygg")]) -> dict:
        return kall(tjeneste.avbryt, jobb_id)

    @mcp.tool(
        description="Helsesjekk: versjon, om bygging er klar og låst, GPU-navn, brukt og ledig grafikkminne, Blender-versjon, antall i kø og ledig plass på /data.",
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    def helse() -> dict:
        return kall(tjeneste.helse)

    @mcp.tool(
        description=(
            "Gir beskjed om brukerens PC, som hjelper serveren med rendering når den er på. Til vanlig trengs den ikke: PC-en "
            "holdes fri i spilletiden, og er den av, tar serveren alt. Bruk hold_fri når brukeren sier at han spiller eller "
            "trenger PC-en, og ledig når han sier at den kan brukes i spilletiden. Gjelder alle trådene, og en jobb som går på "
            "PC-en, flyttes til serveren uten at ferdige bilder går tapt. vanlig opphever beskjeden."
        ),
        annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True),
    )
    def pc_bruk(
        valg: Annotated[Literal["hold_fri", "ledig", "vanlig"], Field(description="Hva PC-en skal brukes til")],
        timer: Annotated[float, Field(description="Hvor lenge beskjeden gjelder.", gt=0, le=72)] = 4,
    ) -> dict:
        return kall(tjeneste.pc_bruk, valg, timer)

    return mcp


def lag_app(cfg: Config, tjeneste: Tjeneste):
    mcp = lag_mcp(tjeneste)
    # Stateless: ingen økter som forsvinner når containeren startes på nytt.
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    app = BearerNokkel(app, cfg.mcp_token)
    return PcKall(app, tjeneste.hjelper, cfg.pc_token) if tjeneste.hjelper else app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    cfg = Config.fra_miljo()
    os.environ.pop("PC_TOKEN", None)
    os.environ.pop("MCP_TOKEN", None)  # Blender-prosessene skal ikke arve nøkkelen
    sperre.skjul_prosess()
    if len(cfg.mcp_token) < 16:
        log.error("MCP_TOKEN mangler eller er kortere enn 16 tegn. Sett en lang tilfeldig nøkkel i Unraid-malen.")
        sys.exit(1)
    if cfg.pc_token and (len(cfg.pc_token) < 16 or cfg.pc_token == cfg.mcp_token):
        log.error("PC_TOKEN må være minst 16 tegn, og en annen enn MCP_TOKEN.")
        sys.exit(1)
    for mappe in (cfg.data_dir, cfg.config_dir):
        if not os.path.isdir(mappe):
            log.error("Mappen %s finnes ikke. Sjekk stiene i Unraid-malen.", mappe)
            sys.exit(1)
    os.makedirs(cfg.render_dir, exist_ok=True)

    gpuer = gpu.les_gpuer()
    if gpuer:
        for g in gpuer:
            log.info("GPU: %s, %s GB ledig av %s GB", g["navn"], g["ledig_gb"], g["totalt_gb"])
    else:
        log.warning("Fant ingen GPU med nvidia-smi. Sjekk --runtime=nvidia og NVIDIA_VISIBLE_DEVICES.")

    ko = Ko(cfg.ko_db)
    for jid in ko.gjenopprett_etter_omstart():
        log.info("Gjenopptar jobb %s etter omstart", jid)
    renderer = Renderprosess(cfg, ko)
    tjeneste = Tjeneste(cfg, ko, renderer)
    log.info("Blender: %s", tjeneste.blender_versjon)
    renderer.start()
    log.info("Bygging: %s", tjeneste.bygger.helse())
    tjeneste.bygger.start()
    if tjeneste.hjelper:
        tjeneste.hjelper.start()
        log.info("PC-en kan hjelpe til. Stengt: %s", cfg.pc_stengt or "aldri")

    log.info("MCP-serveren lytter på port %s, endepunkt /mcp", cfg.port)
    uvicorn.run(lag_app(cfg, tjeneste), host="0.0.0.0", port=cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
