"""Oppstartsskript for renderingen. Kjøres inne i Blender med --python før renderingen starter.

Leser jobbens innstillinger fra filen i miljøvariabelen RENDER_JOBB (jobb.json).
Slår på GPU-en (OPTIX, ellers CUDA) og legger på motor, samples og oppløsning.
Finnes ingen GPU, avsluttes Blender med kode 3, med mindre ALLOW_CPU=true.
Mangler noe som var med da kopien ble laget, avsluttes Blender med kode 4, så et ufullstendig bilde aldri leveres.
Linjer som starter med 'RENDER-' leses av renderprosessen.
"""

import json
import os
import sys

import bpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helhet import kort_liste, mangler, oversett_lenkede_bilder  # noqa: E402

GPU_TYPER = ("OPTIX", "CUDA")


def melding(tekst: str) -> None:
    print(tekst, flush=True)


def feil(tekst: str, kode: int) -> None:
    melding(f"RENDER-FEIL: {tekst}")
    sys.stdout.flush()
    os._exit(kode)  # sys.exit stopper ikke alltid Blender fra å fortsette med renderingen


def slaa_paa_gpu() -> str | None:
    """Returnerer navnet på GPU-ene som brukes, eller None."""
    prefs = bpy.context.preferences.addons["cycles"].preferences
    for typ in GPU_TYPER:
        try:
            prefs.compute_device_type = typ
        except TypeError:
            continue
        prefs.refresh_devices()
        enheter = [d for d in prefs.devices if d.type == typ]
        if not enheter:
            continue
        for d in prefs.devices:
            d.use = d.type == typ
        return f"{typ}: " + ", ".join(d.name for d in enheter)
    return None


def sjekk_at_alt_er_med(info: dict) -> None:
    sti = json.loads(os.environ.get("RENDER_STIER", "{}"))
    if sti:
        antall = oversett_lenkede_bilder(**sti)
        if antall:
            melding(f"RENDER-STIER: rettet {antall} stier i lenkede filer")
    borte = [b for b in mangler() if b not in set(info.get("manglet_fra_for", []))]
    if "manglet_fra_for" not in info:  # sendt før 0.6.0, så det er ukjent hva originalen manglet
        borte = [b for b in borte if b.startswith("Lenket fil")]
    if borte:
        feil(f"Mangler på denne maskinen, så bildet ville blitt ufullstendig: {kort_liste(borte)}", 4)


def main() -> None:
    jobb = json.load(open(os.environ["RENDER_JOBB"], encoding="utf-8"))
    inn = jobb["innstillinger"]
    tillat_cpu = os.environ.get("ALLOW_CPU", "false").strip().lower() in ("1", "true", "ja", "yes", "on")
    sjekk_at_alt_er_med(jobb.get("info") or {})
    scene = bpy.context.scene
    r = scene.render

    motor = inn.get("motor") or "fra_fil"
    if motor != "fra_fil":
        r.engine = motor
    melding(f"RENDER-MOTOR: {r.engine}")

    r.use_overwrite = False  # ferdige bilder hoppes over ved omstart
    r.use_placeholder = False
    if inn.get("opplosning_prosent"):
        r.resolution_percentage = int(inn["opplosning_prosent"])

    samples = inn.get("samples")
    if r.engine == "CYCLES":
        if samples:
            scene.cycles.samples = int(samples)
        gpu = slaa_paa_gpu()
        if gpu:
            scene.cycles.device = "GPU"
            melding(f"RENDER-GPU: {gpu}")
        elif tillat_cpu:
            scene.cycles.device = "CPU"
            melding("RENDER-GPU: ingen GPU funnet, rendrer på prosessoren fordi ALLOW_CPU=true")
        else:
            feil(
                "Blender fant ingen GPU (OPTIX eller CUDA). Sjekk at containeren har --runtime=nvidia "
                "og riktig NVIDIA_VISIBLE_DEVICES. Sett ALLOW_CPU=true for å tillate rendering på prosessoren.",
                3,
            )
    elif r.engine.startswith("BLENDER_EEVEE"):
        if samples:
            scene.eevee.taa_render_samples = int(samples)
        melding("RENDER-GPU: EEVEE bruker GPU-en via EGL")

    melding(
        f"RENDER-OPPSETT: {r.resolution_x}x{r.resolution_y} @ {r.resolution_percentage}%, "
        f"samples {samples or 'fra filen'}"
    )


try:
    main()
except SystemExit:
    raise
except Exception as unntak:  # noqa: BLE001
    feil(f"Oppstartsskriptet feilet: {unntak!r}", 2)
