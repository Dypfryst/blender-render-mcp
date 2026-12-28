"""Kjører byggeskriptet inne i Blender, etter at sperren er satt.

    blender -b [fil.blend] --factory-startup --disable-autoexec --python kjor_bygg.py

Miljøvariabler: BYGG_SKRIPT (skriptet), BYGG_LAGRE_SOM (kopi i prosjektet, valgfri), BYGG_ARG (JSON-liste).
Setter skriptet variabelen «resultat», kommer den med i svaret som JSON.
"""

import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import byggmiljo  # noqa: E402


def main() -> int:
    fil = os.environ["BYGG_SKRIPT"]
    lagre_som = os.environ.get("BYGG_LAGRE_SOM")
    with open(fil, encoding="utf-8") as f:
        kode = f.read()
    if lagre_som:  # skrives her, innenfor sperren, og ikke av tjenesten
        os.makedirs(os.path.dirname(lagre_som), exist_ok=True)
        with open(lagre_som, "w", encoding="utf-8") as f:
            f.write(kode)
        fil = lagre_som
    os.chdir(byggmiljo.PROSJEKT)
    sys.path.insert(0, os.path.dirname(fil))
    sys.argv = [fil, *json.loads(os.environ.get("BYGG_ARG", "[]"))]
    navnerom = {"__name__": "__main__", "__file__": fil}
    try:
        exec(compile(kode, fil, "exec"), navnerom)
    except SystemExit as slutt:
        if slutt.code not in (None, 0):
            print(f"BYGG-FEIL: Skriptet avsluttet med {slutt.code}", flush=True)
            return 1
    except BaseException as feil:  # noqa: BLE001
        traceback.print_exc()
        linje = next((r.lineno for r in reversed(traceback.extract_tb(feil.__traceback__)) if r.filename == fil), None)
        print(f"BYGG-FEIL: {type(feil).__name__}: {feil}".replace("\n", " ") + (f" (linje {linje})" if linje else ""), flush=True)
        return 1
    if "resultat" in navnerom:
        with open(os.path.join(byggmiljo.UT, "resultat.json"), "w", encoding="utf-8") as f:
            json.dump(navnerom["resultat"], f, ensure_ascii=False, indent=1, default=str)
    return 0


kode = main()
sys.stdout.flush()
sys.stderr.flush()
os._exit(kode)  # Blender rydder ellers opp i flere sekunder, og kan krasje mens det skjer
