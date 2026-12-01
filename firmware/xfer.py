# Transfer von Programmen (.mic) zum und vom 2090.
#
#   Upload   direkt: ueber die Eingaenge des 2090 (wie PGM 1 mit dem 2095, ca. 130 ms je Befehl)
#            Ton:    Kassettensignal auf GPIO0 ins 2095 (tape.play_runs), am 2090 HALT PGM 1
#   Download Ton:    Kassettensignal vom 2095 an GPIO1 aufzeichnen und zu Befehlen dekodieren
#                    (der 2090 sendet nur mit gestecktem 2095, PGM 2); Ergebnis: mics/<name>.mic
#
# Die Programme liegen als Textdateien im Ordner mics/ (mic_*-Funktionen). Der Ordner heisst mics, das
# Modul nicht: MicroPython wuerde bei "import mics" sonst den Ordner statt der Datei laden.
#
# Aufnahme und Wiedergabe laufen blockierend (Weboberflaeche steht dann still).
# Nur das Warten auf den ersten Ton laeuft asynchron und laesst sich abbrechen.
import gc
import os
import time

import uasyncio as asyncio
from machine import ADC, Pin

import core
import tape
import tapecodec
from core import log, setOutputs, stop_sound
from hw import TAPE_IN_ADC, TAPE_IN_PIN, out_1, out_2, out_3


# ---------- Direkt zum 2090 (ueber die Eingaenge) ----------

delay_bit_us = 10000
delay_after_value_us = 10000

def clock_signal(pin, delay_us):
    pin.value(1)
    time.sleep_us(delay_us // 2)
    pin.value(0)
    time.sleep_us(delay_us // 2)

def load_instruction_to_busch2090(instr):

    for y in range(3):

        mask = 1

        for z in range(4):

            out_1.value(1 if (int(instr[y], 16) & mask) else 0)

            if y == 0 and z == 0:
                out_3.value(1)
                time.sleep_us(delay_bit_us)
            else:
                clock_signal(out_2, delay_bit_us)

            mask <<= 1

    setOutputs(0)
    time.sleep_us(delay_after_value_us)

def is_valid(instr):
    return len(instr) == 3 and all(c in "0123456789ABCDEF" for c in instr)

MIC_MAX_STEPS = 256     # Programmspeicher des 2090

def mic_instructions(text):
    """Befehle aus dem Text einer .mic-Datei: erste 3 Zeichen jeder Zeile,
    I/L -> 1, O/Q -> 0, nur gueltige Hex-Befehle. Gleiche Regeln wie
    micInstructions() in index.html."""
    if text.startswith("\ufeff"):
        text = text[1:]                                   # BOM
    out = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.strip().upper()
        if len(line) < 3:
            continue
        instr = (line[0:3]
            .replace("I", "1")
            .replace("L", "1")
            .replace("O", "0")
            .replace("Q", "0"))
        if is_valid(instr):
            out.append(instr)
    return out

def multipart_file(body, content_type, field="file"):
    """Inhalt des Formularfelds `field` aus multipart/form-data, sonst None."""
    i = content_type.find("boundary=")
    if i < 0:
        return None
    boundary = content_type[i + 9:].split(";")[0].strip().strip('"')
    if not boundary:
        return None
    marker = b'; name="' + field.encode() + b'"'
    for part in body.split(b"--" + boundary.encode()):
        head_end = part.find(b"\r\n\r\n")
        if head_end < 0 or marker not in part[:head_end]:
            continue
        data = part[head_end + 4:]
        if data.endswith(b"\r\n"):
            data = data[:-2]                              # Zeilenende vor der naechsten Grenze
        return data
    return None

def send_busch_instructions(instructions):
    log("Upload: sending {} instructions (2090 in PGM 1, about {} s)".format(
        len(instructions), (len(instructions) * 13 + 99) // 100))
    try:
        for instr in instructions:
            load_instruction_to_busch2090(instr)
    except Exception as e:
        log("Upload error: " + str(e))
        setOutputs(0)
        return
    setOutputs(0)
    log("Upload: done - now press RESET on the 2090")


def parse_request(body, ctype):
    """Befehle aus der Anfrage: (liste, None) oder (None, (text, status))."""
    # Formular aus dem Browser (multipart/form-data, Feld "file") oder die Datei
    # direkt als Body (z. B. curl --data-binary @prog.mic -H "Content-Type: text/plain").
    if ctype.startswith("multipart/form-data"):
        data = multipart_file(body, ctype)
        if data is None:
            return None, ("No MIC file in upload", 400)
    else:
        data = body

    try:
        text = data.decode()
    except UnicodeError:
        return None, ("MIC file is not a text file", 400)
    return mic_check(text)


# ---------- Dateien in mics/ ----------

MIC_DIR = "mics"


def mic_valid_name(name):
    if not 0 < len(name) <= 24:
        return False
    for c in name:
        if c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_":
            return False
    return True


def mic_path(name):
    return MIC_DIR + "/" + name + ".mic"


def _mkdir():
    try:
        os.mkdir(MIC_DIR)
    except OSError:
        pass


def mic_read(name):
    """Text der Datei. OSError, wenn es sie nicht gibt."""
    with open(mic_path(name)) as f:
        return f.read()


def mic_check(text):
    """Pruefung eines .mic-Texts: (Befehle, None) oder (None, (Meldung, Status))."""
    instr = mic_instructions(text)
    if not instr:
        return None, ("No valid instructions in MIC file", 400)
    if len(instr) > MIC_MAX_STEPS:
        return None, ("Too many instructions ({}), the 2090 has {} program steps".format(
            len(instr), MIC_MAX_STEPS), 400)
    return instr, None


def mic_save(name, text):
    """Text speichern (mit Pruefung). Rueckgabe: (Anzahl Befehle, None) oder (None, (Meldung, Status))."""
    instr, err = mic_check(text)
    if err:
        return None, err
    _mkdir()
    with open(mic_path(name), "w") as f:
        f.write(text)
    return len(instr), None


def mic_save_program(name, prog, comment):
    """Befehle (Zahlen) als .mic speichern."""
    _mkdir()
    with open(mic_path(name), "w") as f:
        f.write("; " + comment + "\n")
        for v in prog:
            f.write("{:03X}\n".format(v))


def mic_delete(name):
    os.remove(mic_path(name))


def mic_files():
    out = []
    try:
        names = sorted(os.listdir(MIC_DIR))
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".mic") or not mic_valid_name(fn[:-4]):
            continue
        try:
            with open(MIC_DIR + "/" + fn) as f:
                steps = len(mic_instructions(f.read()))
            out.append({"name": fn[:-4], "steps": steps})
        except (OSError, ValueError, MemoryError):
            pass
    return out


# ---------- Ablauf (Weboberflaeche: /xfer) ----------

IDLE, ARMED, REC, PLAY = 0, 1, 2, 3
state = IDLE                 # Zustand (auch fuer die Oberflaeche)
task = None


def _num(args, key, default, lo, hi):
    try:
        v = int(args.get(key, default))
    except ValueError:
        v = default
    return max(lo, min(hi, v))


async def record_task(name, wait_s, max_s, end_s, hold_s, buzzer, raw):
    global state
    try:
        await asyncio.sleep_ms(100)          # erst die Antwort an den Browser senden
        if TAPE_IN_ADC:
            pin = adc = ADC(Pin(TAPE_IN_PIN), atten=ADC.ATTN_0DB)
        else:
            pin = Pin(TAPE_IN_PIN, Pin.IN, Pin.PULL_DOWN)
        gc.collect()
        cap, rec = tape.MAX_RUNS, None
        while rec is None:
            try:
                rec = tape.Recorder(cap)
            except MemoryError:
                cap //= 2
                if cap < 200:
                    log("Download: not enough memory")
                    return
                gc.collect()
        log("Download: waiting for the signal ({} s); 2090: HALT PGM 2, start the 2095".format(wait_s))
        level = None
        if TAPE_IN_ADC:
            found = await tape.wait_signal_adc(adc, wait_s)
            t0 = None
            if found:
                t0 = found[0]
                level = tape.schmitt(adc.read_u16, found[1], found[2])
        else:
            t0 = await tape.wait_signal(pin, wait_s)
        if t0 is None:
            log("Download: no signal")
            return
        state = REC
        rec.start = t0
        why = tape.capture(pin, rec, max_s * 1000000, end_s * 1000000, hold_s * 1000000, level,
                           tape.buzzer_tone(tape.NOMINAL_HZ) if buzzer else None)
        state = IDLE
        if buzzer:
            stop_sound()
        log("Download: recorded {} runs, {:.1f} s ({})".format(
            rec.n, rec.total / 1e6,
            {"end": "signal ended", "hold": "steady tone", "max": "max time", "full": "memory full"}[why]))
        if raw and rec.n:
            tape.save(name, rec)
            log("Download: raw runs saved as tapes/{}.tap".format(name))
        if rec.n == 0:
            return
        try:
            prog, notes = tapecodec.runs_to_words(rec.buf, rec.n)
        except ValueError as e:
            log("Download: {}".format(e))
            return
        rec = None
        gc.collect()
        for n in notes:
            log("Download: " + n)
        while prog and prog[-1] == 0:
            prog.pop()                       # leere Adressen (000) am Ende
        if not prog:
            log("Download: no program found on the tape")
            return
        mic_save_program(name, prog, "from the 2095 tape signal, {} steps".format(len(prog)))
        log("Download: saved mics/{}.mic ({} steps)".format(name, len(prog)))
    except asyncio.CancelledError:
        log("Download: cancelled")
    except OSError as e:
        log("Download error: " + str(e))
    finally:
        state = IDLE
        if buzzer:
            stop_sound()
        gc.collect()


async def play_task(prog, leader_us, pad, buzzer):
    global state
    try:
        await asyncio.sleep_ms(200)          # erst die Antwort an den Browser senden
        log("Upload: playing tape signal ({} words); 2090: HALT PGM 1 within {} s".format(len(prog), leader_us // 1000000))
        tape.play_runs(tapecodec.iter_runs(prog, leader_us, 3000000, pad), tape.NOMINAL_HZ, buzzer)
        log("Upload: done")
    except Exception as e:
        # z. B. RuntimeError "out of PWM timers": im Log melden statt "Task exception wasn't retrieved"
        log("Upload error: {}: {}".format(type(e).__name__, e))
    finally:
        state = IDLE
        gc.collect()


def control(args, body, ctype, prepare):
    """POST /xfer: dir = up | down, via = direct | tone, name = <mics/name>, body = .mic vom PC
    (nur Upload); action = stop bricht das Warten auf den Ton ab. `prepare()` stoppt vorher
    Userscript und Matrix. Rueckgabe: Text oder (Text, Status)."""
    global state, task
    if args.get("action", "") == "stop":
        if state == ARMED and task:
            task.cancel()
            return "Cancelled"
        return "Nothing to cancel"
    direction = args.get("dir", "")
    via = args.get("via", "")
    if direction not in ("up", "down") or via not in ("direct", "tone"):
        return "Invalid dir/via", 400
    if direction == "down" and via == "direct":
        return "Download works only with the 2095 (PGM 2 needs the interface): use via=tone", 400
    name = args.get("name", "")
    if state != IDLE:
        return "Transfer busy", 409
    # Mithoeren ueber den Buzzer: nur wenn er insgesamt an ist (Schalter /buzzer), &buzzer=0 schaltet ihn fuer diesen Lauf ab
    buzzer = core.buzzer_on and args.get("buzzer", "1") != "0"

    if direction == "down":
        if not mic_valid_name(name):
            return "Name must be 1-24 letters, digits, - or _", 400
        wait_s = _num(args, "wait", 60, 1, 600)
        max_s = _num(args, "max", 300, 1, tape.MAX_CAPTURE_S)
        end_s = _num(args, "end", 2, 1, 30)
        hold_s = _num(args, "hold", 3, 0, 30)
        prepare()
        state = ARMED
        task = asyncio.create_task(record_task(name, wait_s, max_s, end_s, hold_s, buzzer, args.get("raw") == "1"))
        return ("Waiting for the tape signal ({} s): on the 2090 press HALT PGM 2, start the 2095. "
                "Recording ends after {} s of silence or {} s of steady tone, at the latest after {} s").format(
                    wait_s, end_s, hold_s, max_s)

    # Upload: Quelle ist die Datei vom PC (Body) oder mics/<name>.mic
    if body:
        instr, err = parse_request(body, ctype)
    else:
        if not mic_valid_name(name):
            return "Name must be 1-24 letters, digits, - or _", 400
        try:
            instr, err = mic_check(mic_read(name))
        except OSError:
            return "MIC not found: " + name, 404
    if err:
        return err
    prepare()
    if via == "direct":
        send_busch_instructions(instr)     # synchron, zeitkritisch (ca. 130 ms pro Befehl)
        return "MIC transfer done ({} instructions)".format(len(instr))
    leader_s = _num(args, "leader", 12, 3, 30)
    pad = tapecodec.MAX_STEPS if args.get("full") == "1" else 0
    prog = [int(i, 16) for i in instr]
    gc.collect()
    state = PLAY
    task = asyncio.create_task(play_task(prog, leader_s * 1000000, pad, buzzer))
    secs = leader_s + 3 + (max(pad, len(prog)) * 15) // 16
    return ("Playing the tape signal ({} instructions, about {} s): press HALT PGM 1 on the 2090 "
            "during the first {} s (the web page is unresponsive until it ends)").format(len(prog), secs, leader_s)
