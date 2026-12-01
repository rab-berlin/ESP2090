# Tape (Hardware-Teil): Kassettensignal des 2095 aufzeichnen und wieder abspielen.
# Die Aufgaben (Upload/Download) und die Deutung der Bits stehen in xfer.py und tapecodec.py.
#
# Das Signal besteht aus drei Toenen (saubere Rechtecke, 480, 960 und 1920 Hz),
# die abwechselnd anliegen (ein Bit ca. 62,5 ms, ein Wort 937,5 ms). Aufgezeichnet wird
# nicht jede Flanke, sondern ein "Lauf": Tonklasse (0 = 480, 1 = 960, 2 = 1920 Hz,
# 3 = Pause) und Dauer in us, 4 Byte je Lauf. Aus den Perioden der Aufnahme wird
# je Ton die mittlere Frequenz bestimmt (nur fuer die Rohdatei, siehe save).
#
#   Eingang  hw.TAPE_IN_PIN   (GPIO1)  3,3 V; entweder ueber den ADC (hw.TAPE_IN_ADC, Signal von
#                                     ca. 0..264 mV direkt) oder als Logikeingang hinter einem Komparator
#   Ausgang  hw.TAPE_OUT_PIN  (GPIO0)  PWM 50 %, 3,3 V
#
# Aufnahme und Wiedergabe laufen blockierend (Weboberflaeche steht dann still), weil
# jeder Wechsel in den Event-Loop das Timing stoeren wuerde - wie beim Upload zum 2090.
# Nur das Warten auf den Beginn der Aufnahme laeuft asynchron und laesst sich abbrechen.
import os
import struct
import time

import uasyncio as asyncio
from machine import Pin, PWM

from hw import TAPE_OUT_PIN
from core import buzzer_pwm, stop_sound


# ----- Signal -----
NOMINAL_HZ = (480, 960, 1920)
NOMINAL_US = (2083, 1042, 521)   # Periode der drei Toene (480, 960, 1920 Hz)
SPLIT_LOW = 1473                 # Periode darueber: 480 Hz (geometrisches Mittel der Nachbarn)
SPLIT_MID = 737                  # Periode darueber: 960 Hz, darunter 1920 Hz
PAUSE = 3                        # Klasse "kein Signal"
PAUSE_MERGE_US = 20000           # kuerzere Pause mitten im Signal (z. B. Aussetzer der Abtastung) wird ueberbrueckt
GAP_US = 5000                    # so lange kein Pegelwechsel: Signal weg (480 Hz wechselt alle 1,04 ms)
DEBOUNCE = 2                     # so viele Perioden in Folge gelten fuer einen Tonwechsel ...
CONFIRM_US = 6000                # ... und muessen mindestens so lange anhalten (ein Bit dauert 62,5 ms)
HOLD_AFTER_RUNS = 4              # ab so vielen Laeufen (Vorton + Daten) zaehlt ein langer Dauerton als Ende

# ----- Speicher und Dateien -----
BUZZER_DUTY = 20000              # Lautstaerke des Mithoerens (wie die Pieptoene in core.py)
ADC_MIN_SWING = 2000             # Hub (16 Bit) ab dem ein Signal anliegt; Rauschen bleibt darunter
ADC_WINDOW_US = 3000             # Messfenster: enthaelt mindestens eine volle Periode jedes Tons
ADC_LOW, ADC_HIGH = 40, 60       # Schwellen in % zwischen Minimum und Maximum (Hysterese)
MAX_RUNS = 6000                  # 4 Byte je Lauf = 24 KB (ein Band hat etwa 3300 Laeufe)
MAX_DUR = (1 << 28) - 1          # Dauer eines Laufs in us (ca. 268 s), damit der Wert klein bleibt
MAX_CAPTURE_S = 500              # ticks_diff reicht nur ueber ca. 536 s
TAPE_DIR = "tapes"
TAG = "# esp2090-tape 1"         # erste Zeile der .tap-Datei (Textformat)
TONE_NAMES = ("480", "960", "1920", "pause")
TONE_CLASS = {"480": 0, "960": 1, "1920": 2, "pause": 3}


def classify(p):
    """Tonklasse zu einer Periode in us."""
    if p > SPLIT_LOW:
        return 0
    if p > SPLIT_MID:
        return 1
    return 2


class Recorder:
    """Baut aus den steigenden Flanken die Laeufe auf (reine Logik, ohne Hardware)."""

    def __init__(self, cap):
        self.buf = bytearray(4 * cap)
        self.cap = cap
        self.n = 0                   # Anzahl Laeufe
        self.total = 0               # Summe der Dauern in us
        self.cur = -1                # Klasse des laufenden Laufs (-1 = noch unbekannt)
        self.start = 0               # Beginn des laufenden Laufs
        self.tp = None               # letzte steigende Flanke
        self.cand = -1               # Kandidat fuer den naechsten Ton
        self.cn = 0
        self.cs = 0                  # Beginn der ersten Periode des Kandidaten
        self.reopen = False          # der Lauf vor der laufenden Pause kann wieder geoeffnet werden
        self.psum = [0, 0, 0]        # Summe und Anzahl der Perioden je Ton
        self.pcnt = [0, 0, 0]

    def _add(self, t_end, cls):
        if self.n >= self.cap:
            return True              # voll: weitere Laeufe verwerfen
        d = time.ticks_diff(t_end, self.start)
        if d < 0:
            d = 0
        elif d > MAX_DUR:
            d = MAX_DUR
        struct.pack_into("<I", self.buf, 4 * self.n, (d << 2) | cls)
        self.n += 1
        self.total += d
        return self.n >= self.cap

    def edge(self, t):
        """Steigende Flanke bei t. True, wenn der Speicher voll ist."""
        tp = self.tp
        self.tp = t
        if tp is None:
            return False
        p = time.ticks_diff(t, tp)
        c = classify(p)
        cur = self.cur
        if cur < 0:
            self.cur = c             # erste vollstaendige Periode legt den Ton fest
            return False
        if c == cur:
            self.cand = -1
            self.psum[c] += p
            self.pcnt[c] += 1
            return False
        if c == self.cand:
            self.cn += 1
        else:
            self.cand = c
            self.cn = 1
            self.cs = tp
        if self.cn < DEBOUNCE or time.ticks_diff(t, self.cs) < CONFIRM_US:
            return False             # Stoerung (z. B. Unterbrechung durch WLAN, fehlende Flanken)
        full = self._add(self.cs, cur)
        self.start = self.cs
        self.cur = c
        self.cand = -1
        return full

    def gap(self, t_last):
        """Kein Pegelwechsel mehr: Der Ton endet beim letzten Wechsel t_last, es beginnt eine Pause."""
        full = False
        self.reopen = False
        if self.cur >= 0 and self.cur != PAUSE:
            full = self._add(t_last, self.cur)
            self.reopen = not full
        elif self.cur < 0 and self.n:
            full = self._add(t_last, PAUSE)      # kurze Stoerung nach einer Pause: Pause bleibt
        self.cur = PAUSE
        self.start = t_last
        self.tp = None
        self.cand = -1
        return full

    def resume(self, t):
        """Erster Pegelwechsel nach einer Pause. Eine Pause am Anfang wird nicht gespeichert."""
        full = False
        if self.reopen and time.ticks_diff(t, self.start) < PAUSE_MERGE_US:
            # kurzer Aussetzer: der Ton davor laeuft weiter (die Pause bleibt in seiner Dauer)
            self.reopen = False
            self.n -= 1
            e = struct.unpack_from("<I", self.buf, 4 * self.n)[0]
            self.total -= e >> 2
            self.cur = e & 3
            self.start = time.ticks_add(self.start, -(e >> 2))
            self.tp = None
            self.cand = -1
            return False
        self.reopen = False
        if self.n:
            full = self._add(t, PAUSE)
        self.cur = -1
        self.start = t
        self.tp = None
        return full

    def finish(self, t_last):
        """Aufnahme beenden: ein laufender Ton wird abgeschlossen, eine Pause am Ende nicht gespeichert."""
        if 0 <= self.cur < PAUSE:
            self._add(t_last, self.cur)
            self.cur = -1

    def periods_ns(self):
        """Mittlere Periode je Ton in ns (aus der Aufnahme, sonst Nennwert)."""
        out = []
        for k in range(3):
            if self.pcnt[k] >= 3:
                out.append(self.psum[k] * 1000 // self.pcnt[k])
            else:
                out.append(NOMINAL_US[k] * 1000)
        return out


def buzzer_tone(freqs):
    """Funktion, die den Buzzer auf die Tonklasse c (0..2, 3 = Pause) stellt. Die PWM laeuft in
    Hardware weiter, kostet also nur beim Umstellen Zeit."""
    def show(c):
        if c == PAUSE:
            buzzer_pwm.duty_u16(0)
        else:
            buzzer_pwm.freq(freqs[c])
            buzzer_pwm.duty_u16(BUZZER_DUTY)
    return show


def capture(pin, rec, max_us, end_us, hold_us=0, level=None, tone=None):
    """Pegel abtasten, bis das Signal end_us lang fehlt (Pause am Ende), nach den ersten
    Datenlaeufen ein Ton hold_us lang unveraendert bleibt (Dauerton am Bandende, 0 = aus),
    max_us um sind oder der Speicher voll ist. Blockierend, rec.start = Zeit des ersten
    Pegelwechsels. level: Funktion, die den Pegel liefert (ADC mit Schwelle), sonst pin.value.
    tone: Funktion(Klasse), wird nur bei einem bestaetigten Tonwechsel gerufen (Mithoeren).
    Rueckgabe: "end", "hold", "max" oder "full"."""
    val = level or pin.value
    shown = -1
    ticks = time.ticks_us
    diff = time.ticks_diff
    t_begin = rec.start
    t_last = t_begin                 # letzter Pegelwechsel
    last = val()
    while True:
        v = val()
        t = ticks()
        if v != last:
            last = v
            t_last = t
            if diff(t, t_begin) > max_us:
                rec.finish(t_last)
                return "max"
            if rec.cur == PAUSE and rec.resume(t):
                return "full"
            if v:
                if rec.edge(t):
                    rec.finish(t_last)
                    return "full"
                if tone and rec.cur != shown and rec.cur >= 0:
                    shown = rec.cur
                    tone(shown)
                if hold_us and rec.n >= HOLD_AFTER_RUNS and diff(t, rec.start) > hold_us:
                    rec.finish(t_last)
                    return "hold"
        else:
            gap = diff(t, t_last)
            if gap > GAP_US:
                if rec.cur != PAUSE:
                    if rec.gap(t_last):
                        return "full"
                    if tone and shown != PAUSE:
                        shown = PAUSE
                        tone(PAUSE)
                elif gap > end_us:
                    return "end"


def schmitt(read, low, high):
    """Pegelfunktion aus einem ADC: High ab Wert > high, Low ab Wert < low (Hysterese)."""
    state = False

    def level():
        nonlocal state
        v = read()
        if state:
            if v < low:
                state = False
        elif v > high:
            state = True
        return state
    return level


async def wait_signal_adc(adc, wait_s):
    """Wie wait_signal, aber mit dem ADC. Rueckgabe: (Zeit, untere Schwelle, obere Schwelle)
    oder None. Ein Signal liegt an, wenn die Werte in einem Fenster um mindestens ADC_MIN_SWING
    schwanken; aus Minimum und Maximum des Fensters ergeben sich die Schwellen. Die Zeit ist
    der Beginn des Fensters (Fehler hoechstens ADC_WINDOW_US, der Vorton verschluckt ihn)."""
    ticks = time.ticks_us
    diff = time.ticks_diff
    read = adc.read_u16
    end = time.ticks_add(time.ticks_ms(), wait_s * 1000)
    while diff(end, time.ticks_ms()) > 0:
        t0 = ticks()
        lo = hi = read()
        while diff(ticks(), t0) < ADC_WINDOW_US:
            v = read()
            if v < lo:
                lo = v
            elif v > hi:
                hi = v
        if hi - lo >= ADC_MIN_SWING:
            span = hi - lo
            return t0, lo + span * ADC_LOW // 100, lo + span * ADC_HIGH // 100
        await asyncio.sleep_ms(2)
    return None


async def wait_signal(pin, wait_s):
    """Auf den ersten Pegelwechsel warten (Event-Loop bleibt bedienbar). Rueckgabe: Zeit
    (ticks_us) des Wechsels oder None. In jedem 3-ms-Fenster wechselt jeder der drei
    Toene mindestens einmal."""
    ticks = time.ticks_us
    diff = time.ticks_diff
    end = time.ticks_add(time.ticks_ms(), wait_s * 1000)
    while diff(end, time.ticks_ms()) > 0:
        v0 = pin.value()
        t_win = time.ticks_add(ticks(), 3000)
        while diff(t_win, ticks()) > 0:
            if pin.value() != v0:
                return ticks()
        await asyncio.sleep_ms(2)
    return None


# ================= DATEIEN =================
def path(name):
    return TAPE_DIR + "/" + name + ".tap"

def save(name, rec):
    try:
        os.mkdir(TAPE_DIR)
    except OSError:
        pass
    p = rec.periods_ns()
    with open(path(name), "w") as f:
        f.write("{}\n# period_ns {} {} {}\n# total_ms {}\n".format(TAG, p[0], p[1], p[2], rec.total // 1000))
        i = 0
        while i < rec.n:
            lines = []
            for k in range(i, min(i + 40, rec.n)):
                e = struct.unpack_from("<I", rec.buf, 4 * k)[0]
                lines.append("{} {}\n".format(TONE_NAMES[e & 3], e >> 2))
            f.write("".join(lines))
            i += 40


# ================= WIEDERGABE =================
def _buf_runs(buf, n):
    for i in range(n):
        e = struct.unpack_from("<I", buf, 4 * i)[0]
        yield e & 3, e >> 2


def play_buf(buf, n, freqs, buzzer=False):
    """Laeufe aus einem Puffer abspielen (blockierend)."""
    play_runs(_buf_runs(buf, n), freqs, buzzer)


_out_pwm = None


def out_pwm():
    """PWM an GPIO0, einmal angelegt und behalten: jede neue PWM belegt einen der 4 LEDC-Timer,
    und auf dem ESP blieben sie nach deinit() belegt ("out of PWM timers")."""
    global _out_pwm
    if _out_pwm is None:
        _out_pwm = PWM(Pin(TAPE_OUT_PIN, Pin.OUT), freq=NOMINAL_HZ[0], duty_u16=0)
    return _out_pwm


def play_runs(runs, freqs, buzzer=False):
    """Laeufe (Klasse, Dauer in us) abspielen (blockierend). Jeder Lauf endet zu einem festen
    Zeitpunkt; die Zeit zum Umstellen der PWM summiert sich also nicht auf."""
    pwm = out_pwm()
    pwm.duty_u16(0)
    ticks = time.ticks_us
    diff = time.ticks_diff
    show = buzzer_tone(freqs) if buzzer else None
    try:
        t_next = ticks()
        for c, us in runs:
            if c == PAUSE:
                pwm.duty_u16(0)
            else:
                pwm.freq(freqs[c])
                pwm.duty_u16(32768)
            if show:
                show(c)
            t_next = time.ticks_add(t_next, us)
            while diff(t_next, ticks()) > 0:
                pass
    finally:
        pwm.duty_u16(0)             # Pin bleibt Low; die PWM bleibt angelegt (siehe out_pwm)
        if buzzer:
            stop_sound()
