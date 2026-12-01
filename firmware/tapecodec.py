# Kassettenformat des Cassetten-Interface 2095: Befehle <-> Laeufe (Ton + Dauer).
# Laeuft auf dem ESP und am PC (tools/tap2mic.py), deshalb nur einfache Sprachmittel.
#
# Format (aus einer echten Aufnahme abgeleitet, siehe docs/Tape.md):
#   Vorton und Schlusston 1920 Hz. Je Befehl ein Wort: 12 Bits (960 Hz = 1, 480 Hz = 0), danach
#   als Trenner 1920 Hz. Ein Wort dauert 60 Teilschritte zu 15,625 ms = 937,5 ms: 49 Teilschritte
#   Daten, 11 Teilschritte Trenner. Die Bits sind die drei Hex-Ziffern, hoechstwertige zuerst;
#   innerhalb einer Ziffer kommt das niedrigste Bit zuerst. Die Bitgrenzen liegen bei 4k-1
#   Teilschritten nach dem Ende des Trenners (Bit 0 dauert 3 Teilschritte, die anderen 4); nach Bit 11
#   folgen noch 2 Teilschritte tiefer Ton (480 Hz), dann der Trenner.
#
# Laeufe wie in tape.py: 4 Byte (Dauer_us << 2 | Klasse), Klasse 0 = 480, 1 = 960, 2 = 1920 Hz,
# 3 = Pause.
import struct

TICK_US = 15625
DATA_TICKS = 49
SEP_TICKS = 11
SEP_MIN_US = 100000          # ein 1920-Hz-Lauf ab dieser Dauer ist ein Trenner (ein Bit dauert 62 ms)
PAUSE = 3
MAX_STEPS = 256
MAX_NOTES = 8
MAX_DUR = (1 << 28) - 1


def iter_runs(prog, leader_us=12000000, tail_us=3000000, pad=0):
    """Band zu den Befehlen (Liste von Zahlen 0..4095) als Laeufe (Klasse, Dauer in us):
    Vorton, je Befehl ein Wort, Schlusston. Ein Generator: braucht fast keinen Speicher.
    pad > 0: mit Woertern 000 auf so viele Schritte auffuellen (der 2095 sendet immer 256)."""
    words = len(prog)
    if pad > words:
        words = pad
    last = 2
    dur = leader_us
    for i in range(words):
        w = prog[i] if i < len(prog) else 0
        j = 0
        # (Klasse, Dauer) des Worts: 12 Bits, zwei tiefe Teilschritte, Trenner
        runs = []
        for shift in (8, 4, 0):
            d = (w >> shift) & 15
            for k in range(4):
                runs.append(((d >> k) & 1, (3 if j == 0 else 4) * TICK_US))
                j += 1
        runs.append((0, 2 * TICK_US))
        runs.append((2, SEP_TICKS * TICK_US))
        for cls, us in runs:
            if cls == last:
                dur += us
            else:
                yield last, dur
                last = cls
                dur = us
    if last == 2:
        dur += tail_us
    else:
        yield last, dur
        dur = tail_us
    yield 2, dur


def words_to_runs(prog, leader_us=12000000, tail_us=3000000, pad=0):
    """Wie iter_runs, aber in einem Puffer (4 Byte je Lauf): fuer Tests und den PC.
    Rueckgabe: (Puffer, Anzahl Laeufe)."""
    words = len(prog)
    if pad > words:
        words = pad
    buf = bytearray(4 * (13 * words + 4))
    n = 0
    for cls, us in iter_runs(prog, leader_us, tail_us, pad):
        struct.pack_into("<I", buf, 4 * n, (us << 2) | cls)
        n += 1
    return buf, n


def _tone_bit(data, x):
    """Bit (960 Hz = 1, sonst 0) zur Zeit x; in einer Pause gilt der Ton davor."""
    last = 0
    for cls, a, b in data:
        if cls == PAUSE:
            continue
        if x < b:
            return 1 if cls == 1 else 0
        last = 1 if cls == 1 else 0
    return last


def _margin(data, x):
    """Abstand von x zur naechsten Grenze zwischen 480 und 960 Hz in us (None: keine Grenze)."""
    best = None
    prev = -1
    for cls, a, b in data:
        if cls == PAUSE:
            continue
        if prev >= 0 and prev != cls:
            d = abs(x - a)
            if best is None or d < best:
                best = d
        prev = cls
    return best


def runs_to_words(buf, n):
    """Befehle aus den Laeufen. Rueckgabe: (Liste von Zahlen, Meldungen). ValueError, wenn kein
    Trenner gefunden wird. Die Bandgeschwindigkeit wird aus der typischen Wortlaenge bestimmt."""
    unpack = struct.unpack_from
    # 1. Durchgang: Trenner (lange 1920-Hz-Laeufe) mit Index, Beginn und Ende
    si, sa, sb = [], [], []
    t = 0
    for i in range(n):
        e = unpack("<I", buf, 4 * i)[0]
        d = e >> 2
        if (e & 3) == 2 and d >= SEP_MIN_US:
            si.append(i)
            sa.append(t)
            sb.append(t + d)
        t += d
    if len(si) < 2:
        raise ValueError("no word separators found")
    lengths = [sa[k + 1] - sb[k] for k in range(len(si) - 1)]
    typical = sorted(lengths)[len(lengths) // 2]
    tick = typical // DATA_TICKS
    prog = []
    notes = []
    for k in range(len(lengths)):
        length = lengths[k]
        if abs(length - typical) > 4 * tick:
            if k < len(lengths) - 1 and len(notes) < MAX_NOTES:
                notes.append("word {} (from {:.2f} s): incomplete or distorted ({} instead of {} ms), skipped".format(
                    k, sb[k] / 1e6, length // 1000, typical // 1000))
            continue                                   # (das letzte Wort nach RESET ist immer unvollstaendig)
        data = []
        t = sb[k]
        for i in range(si[k] + 1, si[k + 1]):
            e = unpack("<I", buf, 4 * i)[0]
            data.append((e & 3, t, t + (e >> 2)))
            t += e >> 2
        value = 0
        worst = None
        for digit in range(3):
            d = 0
            for b in range(4):
                bit = digit * 4 + b
                x = sb[k] + (4 * bit + 1) * typical // DATA_TICKS
                if _tone_bit(data, x):
                    d |= 1 << b
                m = _margin(data, x)
                if m is not None and (worst is None or m < worst):
                    worst = m
            value = value * 16 + d
        if worst is not None and worst * 5 < tick * 4 and len(notes) < MAX_NOTES:
            notes.append("word {} ({:03X}): a bit lies only {:.1f} steps from a tone change".format(k, value, worst / tick))
        prog.append(value)
    return prog, notes
