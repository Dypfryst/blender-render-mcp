# Endringslogg

## 0.6.0 – 2027-01-02

- Retting: PC-en leverte bilder uten det som var lenket inn (trær, folk, møbler), uten feilmelding. Kopien hadde `/data`-stier til de lenkede filene, og de finnes ikke i Windows. Stiene er nå relative.
- Ufullstendige bilder stoppes: før rendringen sjekkes det at alle lenkede filer og teksturer er med. Mangler noe på PC-en, tar serveren jobben. Mangler noe på serveren, feiler jobben med en liste.
- Mangler det noe allerede i filen som sendes inn, står det i advarslene.
- Teksturer inne i lenkede filer får riktig sti på begge maskinene.
- Scener som ikke får plass i grafikkminnet på serveren, går til PC-en når den er på.
- Tunge scener (over 500 MB å åpne) går på serveren når den er ledig, fordi PC-en bruker minutter på å hente dem over nettet.
- `send_render` sier fra når en bygge-jobb i samme prosjekt ikke er ferdig, og samler advarselen om lenkede filer på én linje.
- `PC_PROTOKOLL` er 2: hjelperen på PC-en må oppdateres. Til det er gjort, tar serveren alle jobbene.

## 0.5.0 – 2027-01-01

- PC-en kan rendre jobber fra samme kø når den er på. Den er stengt 19:00–23:00 (`PC_STENGT`), og er den av, tar serveren alt. Slås på med `PC_TOKEN` og `pc/installer.ps1`.
- Nytt verktøy `pc_bruk`: hold PC-en fri, eller si at den er ledig i spilletiden. Gjelder alle trådene.
- `status`, `koen` og `helse` viser hvor jobben går.
- Er skjermkortet opptatt av andre, venter jobben i opptil seks minutter. Tar minnet slutt underveis, prøves jobben én gang til.
- Køen får en ny kolonne ved første oppstart. 0.4.0 kan fortsatt lese den.

## 0.4.0 – 2027-01-01

- To bygge-jobber kan kjøre samtidig når de gjelder ulike prosjekter (`BUILD_JOBS`). Samme prosjekt går fortsatt etter hverandre.
- Korte jobber går foran lange i begge køene. En jobb som har ventet i 20 minutter, går ikke lenger bak.
- `blender-bygg` får høyst 14 kjerner, lav prioritet på prosessoren og 32 GB minne, så resten av serveren går foran. Krever ny mal.
- Blir minnet for knapt med to jobber, stoppes den nyeste (`MAX_BUILD_TOTAL_GB`).
- `helse` viser alle bygge-jobbene som kjører, som liste, og hvor mange som kan gå samtidig.

## 0.3.1 – 2026-12-29

- Bygging virker på Unraid. Kjernen der mangler Landlock, så 0.3.0 slo byggingen av. Nå kjører skriptene i en egen container, `blender-bygg`, uten nett, nøkkel og skjermkort, og bare med prosjektmappene.
- I byggecontaineren kan et skript endre alle prosjektene, ikke bare det valgte.
- Skript kan ikke lage symbolske lenker, så ingen lenke kan peke ut av prosjektene.
- Skript stoppes når de fyller disken (`MAX_BUILD_UT_GB` og `MIN_FREE_GB`).
- Ny mal: `unraid/blender-bygg.xml`. De to containerne skal ha samme versjon. `helse` advarer hvis de ikke har det.
- `helse` viser hvilken lås som gjelder.

## 0.3.0 – 2026-12-29

- Nytt verktøy `bygg`: kjører et Python-skript i Blender på serveren, så modeller kan bygges uten Blender på PC-en. Egen kø ved siden av renderkøen.
- Skriptet låses med Landlock til én prosjektmappe, uten TCP og uten tilgang til resten av delingen, oppsettet eller nøkkelen. Mangler Landlock i kjernen, er bygging av.
- SPEC-en sa før at ingen verktøy tar imot fritt Python. Det gjelder nå alle unntatt `bygg`.
- `status`, `resultat`, `avbryt` og `koen` dekker også bygge-jobber. `helse` viser versjonen og om bygging er klar.
- `MCP_TOKEN` arves ikke lenger av Blender-prosessene.
- Nye innstillinger: `MAX_BUILD_MINUTES`, `MAX_BUILD_GB` og `BYGG_UTEN_SPERRE`. Standardverdiene holder, så malen på Unraid trenger bare nytt versjonsnummer.

## 0.2.0 – 2026-12-17

- Blender 5.3.1, låst med sjekksum. Samme versjon skal brukes på PC-en.
- `WIN_PREFIX` kan ha flere stasjoner, skilt med semikolon. Standard er `B:\;Z:\`: svarene bruker B:, og gamle filer med Z:-stier virker fortsatt.
- Rendringen velger OpenGL uttrykkelig. Blender 5.3 bruker ellers Vulkan på Linux, som ikke er prøvd i containeren.
- Unraid-malen peker på en bestemt versjon, ikke `latest`.

## 0.1.1 – 2026-10-07

- Kontaktarket har ikke lenger svart felt øverst og kuttet nederste rad. Miniatyrene beholdt en forskyvning etter `--fit` som `--mosaic` tok med.
- Kontaktarket er et rutenett også med færre enn 9 bilder: 2 × 2 for 2–4 bilder og 3 × 3 for 5–9.
- README: `claude mcp add` bruker `--scope user`, så serveren er tilgjengelig i alle prosjekter.
- SPEC.md bruker navnene `koen` og `opplosning_prosent`, som serveren.
- GitHub Actions: `docker/setup-buildx-action` v4 og `docker/build-push-action` v7, som kjører på Node 24.

## 0.1.0 – 2026-10-05

Første versjon etter SPEC.md.

- MCP-server over Streamable HTTP på `/mcp` med Bearer-nøkkel.
- Verktøyene `send_render`, `status`, `resultat`, `koen`, `avbryt` og `helse`.
- Kø i SQLite med `haster`, og gjenopptak etter omstart fra siste ferdige bilde.
- Selvstendig kopi ved innsending: Windows-stier oversettes, filer pakkes inn, jobber med manglende filer avvises.
- GPU med OPTIX og CUDA som reserve; feiler uten GPU med mindre `ALLOW_CPU=true`.
- Forhåndsvisning, kontaktark og video; frigjøring av grafikkminne i Ollama; varsel med ntfy.
- Blender 5.2.2 LTS, låst med sjekksum.
- Unraid-mal og GitHub Actions som tester og publiserer imaget til ghcr.io.

Avvik fra SPEC.md: `køen` heter `koen` og `oppløsning_prosent` heter `opplosning_prosent`, fordi Claude ikke godtar æøå i verktøy- og parameternavn. `video` er av/på (true/false).
