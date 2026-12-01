# Pinbelegung der Erweiterung (gemeinsam fuer boot.py und main.py)
#
# Signalwege siehe docs/Analyse-Code-und-Schaltplan.md, Abschnitt 1.
from machine import Pin

# Ausgaenge ESP -> Eingaenge des 2090 (Eing1-4, ODER mit den Klemmen Eing1K-4K)
out_1 = Pin(20, Pin.OUT)
out_2 = Pin(21, Pin.OUT)
out_3 = Pin(4, Pin.OUT)
out_4 = Pin(3, Pin.OUT)

# Eingaenge ESP <- Ausgaenge des 2090 (Ausg1-4)
in_1 = Pin(5, Pin.IN, Pin.PULL_DOWN)
in_2 = Pin(6, Pin.IN, Pin.PULL_DOWN)
in_3 = Pin(7, Pin.IN, Pin.PULL_DOWN)
in_4 = Pin(8, Pin.IN, Pin.PULL_DOWN)

OUTPUTS = [out_1, out_2, out_3, out_4]
INPUTS = [in_1, in_2, in_3, in_4]

# GPIO-Eingangsregister des ESP32-C3: (Wert >> 5) & 0xF = in_1 .. in_4 in einem Zugriff
GPIO_IN_REG = 0x6000403C

LED_PIN = 2        # Daten der LED-Matrix (WS2812, 8 x 8)
BUZZER_PIN = 10    # passiver Piezo

# Kassettensignal (tape.py): drei Toene 480 / 960 / 1920 Hz.
# GPIO0 und GPIO1 liegen am Stecker J2 und sind keine Strapping-Pins (GPIO9 = BOOT waere einer).
TAPE_IN_PIN = 1    # Eingang (ADC1 Kanal 1), 3,3 V - nicht 5-V-fest!
TAPE_IN_ADC = True # True: Signal (z. B. 0..264 mV) direkt ueber ca. 1 kOhm, ADC mit Software-Schwelle.
                   # False: Pegelwandler/Komparator davor, GPIO1 als normaler Eingang (schneller, genauer).
TAPE_OUT_PIN = 0   # Ausgang (PWM, 3,3 V)
