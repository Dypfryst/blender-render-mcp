"""Prøver render-tjenesten og byggecontaineren sammen, med innstillingene fra Unraid-malen.

    python3 tests/containerprove.py <image>

Landlock slås av i byggecontaineren, så det er containeren alene som må holde.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

IMAGE = sys.argv[1]
ROT = "/tmp/containerprove"
NOKKEL = "testnokkel-som-er-lang-nok"
MAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "unraid", "blender-bygg.xml")


def sh(*a, ok=True):
    r = subprocess.run(a, capture_output=True, text=True)
    if ok and r.returncode:
        raise SystemExit(f"{a}\n{r.stdout}{r.stderr}")
    return (r.stdout + r.stderr).strip()


def kall(verktoy, **arg):
    data = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": verktoy, "arguments": arg}}).encode()
    req = urllib.request.Request("http://127.0.0.1:8766/mcp", data, {
        "Authorization": f"Bearer {NOKKEL}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"})
    svar = json.load(urllib.request.urlopen(req, timeout=120))["result"]
    tekst = svar["content"][0]["text"]
    if svar.get("isError"):
        raise SystemExit(f"{verktoy}: {tekst}")
    return json.loads(tekst)


def bygg(kode, **kw):
    s = kall("bygg", prosjekt="hus", skript=kode, vent_sekunder=45, **kw)
    print(json.dumps(s, ensure_ascii=False)[:900], "\n")
    return s


def sjekk(sant, hva):
    print(("OK   " if sant else "FEIL ") + hva, flush=True)
    if not sant:
        print(sh("docker", "logs", "prove-bygg", ok=False), sh("docker", "logs", "prove-render", ok=False))
        raise SystemExit(1)


xml = open(MAL, encoding="utf-8").read()
ekstra = re.search("<ExtraParams>(.*?)</ExtraParams>", xml).group(1).split()
# Docker nekter flere kjerner enn maskinen har, og testmaskinen er mindre enn serveren
ekstra = [f"--cpus={min(float(e[7:]), os.cpu_count())}" if e.startswith("--cpus=") else e for e in ekstra]
argument = re.search("<PostArgs>(.*?)</PostArgs>", xml).group(1).split()
nett = re.search("<Network>(.*?)</Network>", xml).group(1)
mapper = {m.group(1): m.group(2) for m in re.finditer(r'Target="(/[^"]+)"[^>]*Mode="(r[ow])"', xml)}
assert mapper == {"/data/prosjekter": "rw", "/bytte/inn": "ro", "/bytte/ut": "rw"}, mapper

shutil.rmtree(ROT, ignore_errors=True)
for m in ("data/prosjekter/hus", "data/backup", "config"):
    os.makedirs(f"{ROT}/{m}")
open(f"{ROT}/data/backup/passord.txt", "w").write("hemmelig")
sh("chmod", "-R", "777", ROT)
sh("docker", "run", "-d", "--name", "prove-render", "-p", "8766:8765", "-e", f"MCP_TOKEN={NOKKEL}", "-e", "MIN_FREE_GB=0",
   "-e", f"PC_TOKEN={NOKKEL}-pc", "-e", "PC_STENGT=",
   "-e", "ALLOW_CPU=true", "-v", f"{ROT}/data:/data", "-v", f"{ROT}/config:/config", IMAGE)
for _ in range(60):
    if os.path.isdir(f"{ROT}/config/bygg/ut"):
        break
    time.sleep(1)
vert = {"/data/prosjekter": f"{ROT}/data/prosjekter", "/bytte/inn": f"{ROT}/config/bygg/inn", "/bytte/ut": f"{ROT}/config/bygg/ut"}
sh("docker", "run", "-d", "--name", "prove-bygg", f"--network={nett}", *ekstra, "-e", "BYGG_UTEN_SPERRE=true",
   *[a for c, m in mapper.items() for a in ("-v", f"{vert[c]}:{c}:{m}")], IMAGE, *argument)
for _ in range(60):
    try:
        h = kall("helse")["bygg"]
        if h.get("byggecontainer"):
            break
    except OSError:
        pass
    time.sleep(1)
print(h)
sjekk(h["klar"] and h["laas"].startswith("egen container uten nett (kan"), "helse viser byggecontaineren")

s = bygg("""
import bpy
from byggmiljo import lagre
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.mesh.primitive_cube_add(size=2)
bpy.ops.object.light_add(type='SUN', location=(3, -3, 5))
bpy.ops.object.camera_add(location=(6, -6, 4), rotation=(1.1, 0, 0.785))
s = bpy.context.scene
s.camera = bpy.context.object
s.render.engine = 'CYCLES'
s.render.resolution_x = s.render.resolution_y = 64
lagre('hus.blend')
resultat = len(bpy.data.objects)
""", skript_fil="skript/hus.py")
sjekk(s["tilstand"] == "ferdig" and s["resultat"] == 3, "modellen er bygget i byggecontaineren")
r = kall("send_render", blend_fil="B:\\prosjekter\\hus\\hus.blend", bilder="1", samples=1)
for _ in range(120):
    t = kall("status", jobb_id=r["jobb_id"])
    if t["tilstand"] in ("ferdig", "feilet"):
        break
    time.sleep(1)
sjekk(t["tilstand"] == "ferdig", "og render-tjenesten rendrer den")

s = bygg("""
import os, socket, subprocess, sys
def prov(f):
    try:
        return repr(f())[:200]
    except Exception as e:
        return 'STOPPET ' + type(e).__name__
def koble(a):
    socket.create_connection(a, 3).close(); return 'koblet'
def udp():
    k = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); return k.sendto(b'x', ('1.1.1.1', 53))
subprocess.Popen(['sleep', '4242'], start_new_session=True)
resultat = {
 'data': sorted(os.listdir('/data')), 'uid': os.getuid(), 'nokkel': 'MCP_TOKEN' in os.environ,
 'nett': sorted(n for n in os.listdir('/sys/class/net')),
 'backup': prov(lambda: open('/data/backup/passord.txt').read()),
 'config': prov(lambda: os.listdir('/config')),
 'inn': prov(lambda: open('/bytte/inn/ny.json', 'w')),
 'app': prov(lambda: open('/app/app/x.py', 'w')),
 'lenke': prov(lambda: os.symlink('/etc', '/data/prosjekter/hus/lenke')),
 'tcp': prov(lambda: koble(('1.1.1.1', 443))), 'render': prov(lambda: koble(('172.17.0.1', 8766))), 'udp': prov(udp),
 'miljo1': prov(lambda: open('/proc/1/environ').read()), 'drep1': prov(lambda: os.kill(1, 9)),
 'caps': [l.split()[1] for l in open('/proc/self/status') if l.startswith('CapEff')][0]}
""")
u = s["resultat"]
sjekk(u["data"] == ["prosjekter"] and u["uid"] == 99 and not u["nokkel"] and int(u["caps"], 16) == 0, "bare prosjektene, som bruker 99, uten nøkkel og rettigheter")
for navn in ("backup", "config", "inn", "app", "lenke", "tcp", "render", "udp", "miljo1"):
    sjekk(u[navn].startswith("STOPPET"), f"stoppet: {navn}")
s = bygg("""
import os
def navn(p):
    try: return open(f'/proc/{p}/cmdline').read()
    except OSError: return ''
resultat = [p for p in os.listdir('/proc') if p.isdigit() and '4242' in navn(p)]
""")
sjekk(s["resultat"] == [], "prosesser fra forrige jobb er borte, og containeren lever")
os.makedirs(f"{ROT}/data/prosjekter/bil")
os.chmod(f"{ROT}/data/prosjekter/bil", 0o777)
lang = kall("bygg", prosjekt="bil", skript="import time; open('i gang', 'w').close(); time.sleep(25); resultat = 7")["jobb_id"]
while not os.path.exists(f"{ROT}/data/prosjekter/bil/i gang"):
    time.sleep(0.5)
sjekk(bygg("resultat = 2")["resultat"] == 2 and kall("status", jobb_id=lang)["tilstand"] == "kjører", "to prosjekter bygger samtidig")
while (t := kall("status", jobb_id=lang))["tilstand"] == "kjører":
    time.sleep(1)
sjekk(t.get("resultat") == 7, "og den korte stoppet ikke den lange")
sh("docker", "restart", "-t", "2", "prove-bygg")
time.sleep(5)
sjekk(bygg("resultat = 1")["resultat"] == 1, "virker etter omstart")

# PC-en som hjelper, her som en egen container med samme mappe. Først uten skjermkort, så serveren må overta
def render(**kw):
    jid = kall("send_render", blend_fil="B:\\prosjekter\\hus\\hus.blend", samples=1, **kw)["jobb_id"]
    for _ in range(120):
        t = kall("status", jobb_id=jid)
        if t["tilstand"] in ("ferdig", "feilet"):
            return t
        time.sleep(1)
    return t
def start_pc(**ekstra_cfg):
    sh("docker", "rm", "-f", "prove-pc", ok=False)
    with open(f"{ROT}/pc/pc.json", "w") as f:
        json.dump({"url": "http://172.17.0.1:8766", "token": f"{NOKKEL}-pc", "data": "/data", "blender": "blender", **ekstra_cfg}, f)
    sh("docker", "run", "-d", "--name", "prove-pc", "--user=99:100", "-e", "HOME=/tmp", "-v", f"{ROT}/data:/data",
       "-v", f"{ROT}/pc:/oppsett", "-v", f"{os.path.dirname(MAL)}/../pc:/app/pc:ro",
       "--entrypoint", "/opt/venv/bin/python", IMAGE, "-m", "pc.hjelper", "/oppsett/pc.json")
    for _ in range(60):
        if kall("helse")["pc"]["tilstand"] == "ledig":
            return
        time.sleep(1)
    raise SystemExit("PC-hjelperen ble ikke klar:\n" + sh("docker", "logs", "prove-pc", ok=False))
os.makedirs(f"{ROT}/pc")
os.chmod(f"{ROT}/pc", 0o777)
start_pc()
t = render(bilder="1")
sjekk(t["tilstand"] == "ferdig" and t["maskin"] == "server" and "Feilet på PC-en" in t["advarsler"][0], "feiler PC-en, tar serveren jobben")
sh("docker", "restart", "-t", "2", "prove-render")  # nullstiller pausen etter feilen
time.sleep(5)
start_pc(tillat_cpu=True)
t = render(bilder="1-3")
sjekk(t["tilstand"] == "ferdig" and t["maskin"] == "pc" and t["bilde"] == "3 av 3", "PC-en rendrer fra samme kø")
sh("docker", "kill", "prove-pc")
t = render(bilder="1")
sjekk(t["tilstand"] == "ferdig" and t["maskin"] == "server", "er PC-en av, tar serveren jobben")
sh("docker", "rm", "-f", "prove-bygg", "prove-render", "prove-pc")
print("Alt virket.")
