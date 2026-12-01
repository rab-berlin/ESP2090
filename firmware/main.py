# Firmware-Version: bei jeder Aenderung an den Geraetedateien erhoehen
# (auch in README.md, Abschnitt Versionen). Angezeigt in der Weboberflaeche.
FW_VERSION = "1.9"

# Die Firmware ist auf mehrere Dateien verteilt, damit der ESP beim Start nie eine
# grosse Datei auf einmal uebersetzen muss (Speicher). Reihenfolge: die groesste
# Datei (microdot) zuerst, solange der Speicher noch frei ist; dazwischen aufraeumen.
#   core.py     Log, Ein-/Ausgaenge zum 2090, Web-Taster, Buzzer
#   matrix.py   LED-Matrix (zeitkritischer Lese-Task)
#   scripts.py  Userscripts: Pruefung, Ausfuehren, Stop
#   tape.py     Kassettensignal aufzeichnen und abspielen (GPIO1 / GPIO0), Hardware-Teil
#   tapecodec.py Kassettenformat des 2095: Befehle <-> Laeufe
#   xfer.py     Transfer von MIC-Programmen: direkt zum 2090, per Kassettenton ueber das 2095, Ordner mics/
#   main.py     Webserver (alle Adressen), WLAN, Autostart, Start
import gc
from microdot import Microdot, Request, Response
gc.collect()
import uasyncio as asyncio
import machine, network, os, json
import core
gc.collect()
import matrix
gc.collect()
import scripts
gc.collect()

gc.collect()

gc.collect()
import tape
gc.collect()
import xfer
gc.collect()
from core import log

app = Microdot()
# Anfragekoerper ueber 2 KB nicht am Stueck in den Speicher lesen (11 KB am Stueck scheitern auf dem
# ESP mit MemoryError); sie bleiben im Stream und werden stueckweise gelesen (read_chunks).
Request.max_body_length = 2048

# ================= UPLOAD =================
@app.post('/busch_upload')
async def busch_upload(req):
    instr, err = xfer.parse_request(req.body or b"", req.headers.get("Content-Type", ""))
    if err:
        return err

    # Der Upload benutzt dieselben Leitungen: laufendes Userscript und Matrix vorher stoppen
    scripts.stop_user_script()                # meldet sich selbst im Log ("User script stopped")
    if matrix.matrix_tasks_running:
        matrix.stop_matrix_tasks()            # ebenso ("LED task stopped")

    xfer.send_busch_instructions(instr)    # synchron, zeitkritisch (ca. 130 ms pro Befehl)

    return "MIC transfer done ({} instructions)".format(len(instr))

# ================= TRANSFER (.mic <-> 2090) =================
# Programme in mics/ auf dem ESP; Upload zum 2090 direkt oder als Ton ueber das 2095, Download
# vom 2095 (Aufnahme des Tons, zu .mic dekodiert), siehe xfer.py.
# POST /xfer?dir=up|down&via=direct|tone&name=x   (Upload: Body = .mic vom PC, sonst mics/x.mic)
#   Download: &wait=60&max=300&end=2&hold=3 Sekunden, Upload per Ton: &leader=12&full=1, beide: &buzzer=0 (nur dieser Lauf ohne Ton; sonst gilt der Schalter /buzzer)
# POST /xfer?action=stop   Warten auf den Ton abbrechen
# Waehrend Aufnahme und Wiedergabe steht die Weboberflaeche still (Timing).
def xfer_prepare():
    # Aufnahme/Wiedergabe brauchen den Event-Loop und die Pins fuer sich
    scripts.stop_user_script()                # meldet sich selbst im Log ("User script stopped")
    if matrix.matrix_tasks_running:
        matrix.stop_matrix_tasks()            # ebenso ("LED task stopped")

@app.post('/xfer')
async def xfer_control(req):
    return xfer.control(req.args, req.body or b"", req.headers.get("Content-Type", ""), xfer_prepare)

@app.get('/mics')
async def mic_list(req):
    return {"state": xfer.state, "files": xfer.mic_files()}

def mic_name(req):
    name = req.args.get("name", "")
    return name if xfer.mic_valid_name(name) else None

@app.post('/mic_save')
async def mic_save(req):
    name = mic_name(req)
    if not name:
        return "Name must be 1-24 letters, digits, - or _", 400
    try:
        data = bytearray()
        await read_chunks(req, data.extend)
        text = bytes(data).decode()
    except UnicodeError:
        return "MIC file is not a text file", 400
    steps, err = xfer.mic_save(name, text)
    if err:
        return err
    return "Saved mics/{}.mic ({} instructions)".format(name, steps)

@app.get('/mic_file')
async def mic_file(req):
    name = mic_name(req)
    try:
        if not name:
            raise OSError
        os.stat(xfer.mic_path(name))
    except OSError:
        return "MIC not found", 404
    return Response.send_file(xfer.mic_path(name), content_type="text/plain")

@app.post('/mic_delete')
async def mic_delete(req):
    name = mic_name(req)
    try:
        if not name:
            raise OSError
        xfer.mic_delete(name)
    except OSError:
        return "MIC not found", 404
    return "Deleted " + name

# ================= ROUTES =================

@app.errorhandler(Exception)
async def any_error(req, exc):
    # Ohne dies meldet Microdot nur "Internal server error"; so steht die Ursache im Log
    log("Error in {} {}: {}: {}".format(req.method, req.path, type(exc).__name__, exc))
    return "{}: {}".format(type(exc).__name__, exc), 500

@app.get('/')
async def index(req):
    # In 1-KB-Stuecken aus der Datei senden, statt die ganze Seite (ca. 13 KB)
    # als Text und noch einmal als Bytes in den Speicher zu legen.
    return Response.send_file("index.html", content_type="text/html; charset=UTF-8")

def is_userscript(name):
    """Nur userscripts/<name>.py, keine Unterordner, kein .. (Schutz vor Versehen)."""
    if not name.startswith("userscripts/"):
        return False
    f = name[len("userscripts/"):]
    return f.endswith(".py") and len(f) > 3 and "/" not in f and "\\" not in f and not f.startswith(".")

SCRIPT_CHECK_MAX = 6000      # Pruefung beim Speichern nur bis zu dieser Groesse (braucht ein Mehrfaches an Speicher)

async def read_chunks(req, sink):
    """Anfragekoerper in Stuecken von 512 Byte an sink(chunk) geben (kleine liegen schon in
    req.body). Kein async-Generator: MicroPython kennt keine."""
    if req.body or not req.content_length:
        sink(req.body or b"")
        return
    left = req.content_length
    while left > 0:
        chunk = await req.stream.read(min(512, left))
        if not chunk:
            break
        left -= len(chunk)
        sink(chunk)

@app.post('/save')
async def save(req):

    name=req.args.get("name","script.py")

    if not is_userscript(name):
        return "Not saved: only .py files in userscripts/ allowed",400

    # stueckweise in die Datei schreiben, nie den ganzen Text im Speicher halten
    size = 0
    try:
        with open(name,"wb") as f:
            def sink(chunk):
                nonlocal size
                f.write(chunk)
                size += len(chunk)
            await read_chunks(req, sink)
    except Exception as e:
        return "Save failed: "+str(e),500

    if size > SCRIPT_CHECK_MAX:
        return "Saved "+name+" ("+str(size)+" bytes, not checked: too big for the check; Run checks it)"
    with open(name) as f:
        body = f.read()
    problem = scripts.script_problem(body)
    if problem:
        return "Saved "+name+" - warning: "+problem+" (Run will refuse it)"
    return "Saved "+name

@app.get('/load')
async def load(req):

    name=req.args.get("name","script.py")

    # In 1-KB-Stuecken aus der Datei senden (wie index.html): grosse Antworten am
    # Stueck schafft Microdot auf dem ESP nicht (ab ca. 12-13 KB).
    try:
        is_dir = os.stat(name)[0] & 0x4000
    except OSError:
        is_dir = None
    if is_dir is None or is_dir:
        return "File not found: "+name,404
    return Response.send_file(name, content_type="text/plain; charset=UTF-8")

@app.get('/run')
async def run(req):

    if scripts.is_running():
        return "Script already running"

    name=req.args.get("name","script.py")

    try:
        with open(name) as f:
            code=f.read()
    except OSError:
        return "File not found: "+name,404

    problem = scripts.script_problem(code)
    if problem:
        return "Not started: "+problem,400

    asyncio.create_task(scripts.run_user_script(code))

    return "Started "+name

@app.get('/stop')
async def stop(req):
    return "Stopped" if scripts.stop_user_script() else "No script"


# ================= LIST PY FILES =================
@app.get("/list_py")
async def list_py(req):
    files = []
    try:
        for f in os.listdir("userscripts"):
            if f.endswith(".py"):
                files.append(f)
    except OSError as e:
        log("Error listing userscripts: "+str(e))
    files.sort(key=lambda f: f.lower())    # alphabetisch, gross/klein egal
    return files

# ================= WEB TASTER =================
async def reset_taste_after(taste_var, delay_ms=500):
    await asyncio.sleep_ms(delay_ms)
    taste_var["pressed"] = False

@app.get('/set_taste')
async def set_taste(req):
    if not scripts.is_running():
        return "No active user script"

    ttype = req.args.get("type","G")
    try:
        val = int(req.args.get("value","0"))
    except ValueError:
        val = 0

    taste_var = core.tasteH if ttype=="H" else core.tasteG

    if val==1:
        taste_var["pressed"] = True
        log(f"Key {ttype} pressed")
        asyncio.create_task(reset_taste_after(taste_var,500))

    return "OK"

async def reset_later(delay_ms=500):
    await asyncio.sleep_ms(delay_ms)
    machine.reset()

# POST: Browser wiederholen POST-Anfragen nicht von selbst. Erst antworten, dann
# neu starten - sonst sieht der Browser einen Verbindungsabbruch, schickt die
# Anfrage nach dem Neustart erneut, und der ESP startet immer wieder neu.
@app.post("/reset")
async def reset(req):
    asyncio.create_task(reset_later())
    return "Restarting..."


@app.get("/matrix_control")
async def matrix_control(req):
    action = req.args.get("action","")

    if action == "start":
        matrix.start_matrix_tasks()
        return "Matrix started"

    if action == "stop":
        matrix.stop_matrix_tasks()
        return "Matrix stopped"

    return "Invalid action"

# ================= STATUS (eine Abfrage fuer die Weboberflaeche) =================
# Der Browser schickt die zuletzt erhaltenen Versionen (lv = Log, mv = Matrix);
# Log und Matrix kommen nur mit, wenn sie sich geaendert haben. Die Anfrage
# laeuft nur, wenn der Matrix-Task abgibt (zwischen zwei Bildern), und stoert
# das Lesen der Nibbles deshalb nicht.
@app.get("/status")
async def status(req):
    try:
        lv = int(req.args.get("lv", "-1"))
        mv = int(req.args.get("mv", "-1"))
    except ValueError:
        lv = mv = -1
    con = req.args.get("con")
    if con in ("0", "1"):
        matrix.CONSOLE_MATRIX = con == "1"
    np = matrix.np
    s = {
        "running": 1 if scripts.is_running() else 0,
        "matrix": 1 if matrix.matrix_tasks_running else 0,
        "sleep": 1 if matrix.matrix_tasks_running and matrix.matrix_asleep else 0,
        "mem": gc.mem_free() if hasattr(gc, "mem_free") else 0,
        "lv": core.log_version,
        "mv": np.version,
        "clk": 1 if core.clock_set else 0,      # 0: der Browser soll die Uhr stellen (POST /time)
    }
    if lv != core.log_version:
        s["log"] = "\n".join(core.log_buffer)
    if mv != np.version and req.args.get("px") != "0":
        s["px"] = np.hex_rows()   # LED-Bild immer (auch Scripts ohne Matrix-Task)
    return s

# Uhr stellen: der Browser schickt seine Ortszeit, die Zeitstempel im Log zeigen sie
# POST /time?y=2026&mo=12&d=1&h=9&mi=5&s=30
@app.post("/time")
async def set_time(req):
    try:
        v = [int(req.args.get(k, "")) for k in ("y", "mo", "d", "h", "mi", "s")]
    except ValueError:
        return "Time: y, mo, d, h, mi, s as numbers", 400
    y, mo, d, h, mi, sec = v
    if not (2020 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31 and 0 <= h < 24 and 0 <= mi < 60 and 0 <= sec < 60):
        return "Time out of range", 400
    core.set_clock(y, mo, d, h, mi, sec)
    return "Clock set"

# ================= WLAN =================
# Bricht das WLAN im Betrieb ab, wird neu verbunden (Zugangsdaten aus wifi.json).
# Alle WIFI_CHECK_S Sekunden wird geprueft. Ein laufender Verbindungsaufbau
# (STAT_CONNECTING) wird bis zu WIFI_CONNECT_S Sekunden abgewartet und nicht
# abgebrochen - sonst kommt eine langsame Verbindung nie zustande.
# Meldungen auf der Konsole und im Web-Log.
WIFI_CHECK_S = 5
WIFI_CONNECT_S = 20

def wifi_message(text):
    print(text)
    log(text)

async def wifi_task():
    sta = network.WLAN(network.STA_IF)
    connecting = getattr(network, "STAT_CONNECTING", None)
    lost = False
    waited = 0                      # Sekunden seit dem letzten Verbindungsversuch
    error_logged = False            # Fehler nur einmal je Abbruch ins Web-Log
    while True:
        await asyncio.sleep(WIFI_CHECK_S)
        if sta.isconnected():
            if lost:
                lost = False
                wifi_message("WiFi reconnected: " + sta.ifconfig()[0])
            continue
        if not lost:
            lost = True
            waited = 0
            error_logged = False
            wifi_message("WiFi lost, reconnecting...")
        else:
            waited += WIFI_CHECK_S
        try:
            busy = connecting is not None and sta.status() == connecting
        except (AttributeError, OSError):
            busy = False
        if busy and waited < WIFI_CONNECT_S:
            continue                # Verbindungsaufbau laeuft noch: nicht abbrechen
        waited = 0
        try:
            with open("wifi.json") as f:
                cfg = json.load(f)
            sta.disconnect()
            sta.connect(cfg["ssid"], cfg["password"])
        except (OSError, ValueError, KeyError) as e:
            print("WiFi reconnect error:", e)
            if not error_logged:
                error_logged = True
                log("WiFi reconnect error: " + str(e))

# ================= AUTOSTART =================
# autostart.json: {"script": "userscripts/x.py", "led": true}. Fehlt die Datei,
# startet nichts automatisch. Nach AUTOSTART_DELAY_MS: erst LED, dann Script
# (mit derselben Pruefung wie Run).
AUTOSTART_FILE = "autostart.json"
AUTOSTART_DELAY_MS = 2000

def autostart_config():
    try:
        with open(AUTOSTART_FILE) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    script = cfg.get("script") or ""
    return {"script": script if is_userscript(script) else "", "led": bool(cfg.get("led"))}

def autostart_save(cfg):
    if not cfg["script"] and not cfg["led"]:
        try:
            os.remove(AUTOSTART_FILE)
        except OSError:
            pass
        return
    with open(AUTOSTART_FILE, "w") as f:
        json.dump(cfg, f)

# ================= AUSRICHTUNG DER LED-MATRIX =================
# rotation.json: {"rotation": 90}. Fehlt die Datei, gilt 0 Grad. Gedreht wird erst
# beim Schreiben auf die LEDs (core.LimitedPixels), fuer Matrix und Userscripts.
ROTATION_FILE = "rotation.json"

def rotation_load():
    try:
        with open(ROTATION_FILE) as f:
            deg = json.load(f).get("rotation", 0)
    except (OSError, ValueError, AttributeError):
        deg = 0
    if not core.np.set_rotation(deg):
        core.np.set_rotation(0)

@app.get("/rotation")
async def rotation_get(req):
    return {"rotation": core.np.rotation}

# Aendern per POST: ?deg=0|90|180|270 (im Uhrzeigersinn), gilt sofort
@app.post("/rotation")
async def rotation_set(req):
    try:
        deg = int(req.args.get("deg", ""))
    except ValueError:
        deg = -1
    if not core.np.set_rotation(deg):
        return "Rotation: only 0, 90, 180 or 270 allowed", 400
    try:
        if deg:
            with open(ROTATION_FILE, "w") as f:
                json.dump({"rotation": deg}, f)
        else:
            try:
                os.remove(ROTATION_FILE)
            except OSError:
                pass
    except OSError as e:
        return "Rotation not saved: " + str(e), 500
    core.np.write()                     # aktuelles Bild sofort in der neuen Lage
    return {"rotation": deg}

# ================= BUZZER AN/AUS =================
# buzzer.json: {"on": false} nur solange er aus ist; fehlt die Datei, ist er an.
BUZZER_FILE = "buzzer.json"

def buzzer_load():
    try:
        with open(BUZZER_FILE) as f:
            core.set_buzzer(json.load(f).get("on", True))
    except (OSError, ValueError, AttributeError):
        core.set_buzzer(True)

@app.get("/buzzer")
async def buzzer_get(req):
    return {"on": 1 if core.buzzer_on else 0}

# POST ?on=0|1: schaltet den Buzzer insgesamt (beep() der Userscripts, Mithoeren beim Tape)
@app.post("/buzzer")
async def buzzer_set(req):
    on = req.args.get("on", "")
    if on not in ("0", "1"):
        return "Buzzer: on=0 or on=1", 400
    core.set_buzzer(on == "1")
    log("Buzzer " + ("on" if on == "1" else "off"))
    try:
        if on == "0":
            with open(BUZZER_FILE, "w") as f:
                json.dump({"on": False}, f)
        else:
            try:
                os.remove(BUZZER_FILE)
            except OSError:
                pass
    except OSError as e:
        return "Buzzer not saved: " + str(e), 500
    return {"on": int(on)}

@app.get("/version")
async def version(req):
    return FW_VERSION

@app.get("/autostart")
async def autostart_get(req):
    return autostart_config()

# Aendern per POST: ?script=userscripts/x.py (leer = kein Script) und/oder ?led=0|1
@app.post("/autostart")
async def autostart_set(req):
    cfg = autostart_config()
    script = req.args.get("script")
    if script is not None:
        if script and not is_userscript(script):
            return "Autostart: only .py files in userscripts/ allowed", 400
        cfg["script"] = script
    led = req.args.get("led")
    if led in ("0", "1"):
        cfg["led"] = led == "1"
    try:
        autostart_save(cfg)
    except OSError as e:
        return "Autostart not saved: " + str(e), 500
    return cfg

async def autostart_task():
    cfg = autostart_config()
    if not cfg["script"] and not cfg["led"]:
        return
    await asyncio.sleep_ms(AUTOSTART_DELAY_MS)
    if cfg["led"] and not matrix.matrix_tasks_running:
        matrix.start_matrix_tasks()
    name = cfg["script"]
    if not name:
        return
    if scripts.is_running():
        return                              # inzwischen von Hand gestartet
    try:
        with open(name) as f:
            code = f.read()
    except OSError:
        log("Autostart: file not found: " + name)
        return
    problem = scripts.script_problem(code)
    if problem:
        log("Autostart: not started: " + problem)
        return
    asyncio.create_task(scripts.run_user_script(code))

# ================= MAIN =================
# Ordner auf dem ESP anlegen, falls sie fehlen (tapes/ nur bei Bedarf, siehe tape.save)
def make_dirs():
    for d in ("userscripts", xfer.MIC_DIR):
        try:
            os.mkdir(d)
        except OSError:
            pass        # gibt es schon

async def main_task():

    make_dirs()
    rotation_load()
    buzzer_load()

    asyncio.create_task(core.buzzer_play_task())
    asyncio.create_task(wifi_task())
    asyncio.create_task(autostart_task())

    print("ESP2090 firmware v" + FW_VERSION)
    log("Server started, firmware v" + FW_VERSION)

    await app.start_server(port=8080)

asyncio.run(main_task())
