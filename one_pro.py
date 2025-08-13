#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# ====== IMPORTS ======
import os, time, wave, datetime, subprocess
import RPi.GPIO as GPIO
from RPLCD.i2c import CharLCD
import pyaudio
from gTTS import gTTS
from dotenv import load_dotenv
from openai import OpenAI

# ====== CONFIGURACIÓN ======
# Pines (BCM)
PIN_TRIG = 23
PIN_ECHO = 24
PIN_LED_VERDE = 17
PIN_LED_ROJO  = 27

# LCD I2C 16x2
LCD_ADDR = 0x27
LCD_COLS, LCD_ROWS = 16, 2

# Lógica presencia
DIST_UMBRAL_CM = 55
AUSENCIA_TIMEOUT_S = 4.0

# Audio
RATE = 16000
CHANNELS = 1
FORMAT = pyaudio.paInt16
CHUNK = 1024
UTTER_MAX_S = 8           # máx. segundos por turno de voz
SILENCE_RMS = 400         # umbral de “silencio” (ajustable)
SILENCE_TAIL_CHUNKS = 8   # cuántos chunks seguidos de silencio para cortar

TMP_DIR = "/tmp/aura_pro"
os.makedirs(TMP_DIR, exist_ok=True)

# OpenAI
load_dotenv()
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
ASR_MODEL  = "whisper-1"
CHAT_MODEL = "gpt-4o-mini"

# ====== HARDWARE INIT ======
GPIO.setmode(GPIO.BCM)
GPIO.setwarnings(False)
GPIO.setup(PIN_TRIG, GPIO.OUT)
GPIO.setup(PIN_ECHO, GPIO.IN)
GPIO.setup(PIN_LED_VERDE, GPIO.OUT)
GPIO.setup(PIN_LED_ROJO,  GPIO.OUT)

lcd = CharLCD('PCF8574', LCD_ADDR, port=1, cols=LCD_COLS, rows=LCD_ROWS, charmap='A02', auto_linebreaks=False)

pa = pyaudio.PyAudio()

# ====== UTILIDADES ======
def led_verde(on): GPIO.output(PIN_LED_VERDE, GPIO.HIGH if on else GPIO.LOW)
def led_rojo(on):  GPIO.output(PIN_LED_ROJO,  GPIO.HIGH if on else GPIO.LOW)

def lcd_msg(l1="", l2=""):
    lcd.clear()
    l1 = (l1 or "")[:LCD_COLS]
    l2 = (l2 or "")[:LCD_COLS]
    lcd.cursor_pos = (0,0); lcd.write_string(l1)
    lcd.cursor_pos = (1,0); lcd.write_string(l2)

def medir_distancia_cm():
    # medición corta con 2 intentos promediados
    lect = []
    for _ in range(2):
        GPIO.output(PIN_TRIG, False)
        time.sleep(0.0002)
        GPIO.output(PIN_TRIG, True)
        time.sleep(0.00001)
        GPIO.output(PIN_TRIG, False)

        t0 = time.time()
        start = None
        while GPIO.input(PIN_ECHO) == 0:
            start = time.time()
            if start - t0 > 0.02: start = None; break
        if start is None: continue

        t0 = time.time()
        end = None
        while GPIO.input(PIN_ECHO) == 1:
            end = time.time()
            if end - t0 > 0.02: end = None; break
        if end is None: continue

        dur = end - start
        dist = dur * 34300 / 2.0
        lect.append(dist)
        time.sleep(0.006)
    if not lect: return 9999.0
    return sum(lect)/len(lect)

def actualizar_lcd_basico(t_c, h):
    ahora = datetime.datetime.now()
    hora_txt  = ahora.strftime("%H:%M")
    fecha_txt = ahora.strftime("%d/%m/%Y")
    t_txt = "--.-C" if t_c is None else f"{t_c:.1f}C"
    h_txt = "--%"  if h   is None else f"{h:.0f}%"
    lcd_msg(f"{hora_txt}  {t_txt} {h_txt}", f"{fecha_txt} BIENVENIDO")

def guardar_wav(path, frames, sample_width):
    wf = wave.open(path, 'wb')
    wf.setnchannels(CHANNELS)
    wf.setsampwidth(sample_width)
    wf.setframerate(RATE)
    wf.writeframes(b''.join(frames))
    wf.close()

def rms_level(frame_bytes):
    # RMS simple para detectar silencio (16-bit)
    count = len(frame_bytes)//2
    if count == 0: return 0
    fmt = f"<{count}h"
    import struct
    samples = struct.unpack(fmt, frame_bytes[:count*2])
    sq = sum(s*s for s in samples)
    return int((sq / count) ** 0.5)

def grabar_utterance(path_out):
    """Graba hasta que detecta silencio o tope de tiempo. Retorna True si grabó algo."""
    stream = pa.open(format=FORMAT, channels=CHANNELS, rate=RATE, input=True, frames_per_buffer=CHUNK)
    frames = []
    sample_width = pa.get_sample_size(FORMAT)

    # fase de “arranque”: tomar 3 chunks para estabilizar
    for _ in range(3):
        data = stream.read(CHUNK, exception_on_overflow=False)
        frames.append(data)

    # grabación con corte por silencio
    start_time = time.time()
    silence_streak = 0
    anything_spoken = False

    while True:
        data = stream.read(CHUNK, exception_on_overflow=False)
        frames.append(data)
        level = rms_level(data)
        if level > SILENCE_RMS:
            silence_streak = 0
            anything_spoken = True
        else:
            silence_streak += 1

        if silence_streak >= SILENCE_TAIL_CHUNKS:
            break
        if time.time() - start_time > UTTER_MAX_S:
            break

    stream.stop_stream()
    stream.close()

    if anything_spoken:
        guardar_wav(path_out, frames, sample_width)
        return True
    return False

def tts_play(texto):
    mp3_path = os.path.join(TMP_DIR, "resp.mp3")
    tts = gTTS(text=texto, lang='es')
    tts.save(mp3_path)
    # reproducir por salida predeterminada (configura tu BT como default)
    subprocess.call(["mpg123", "-q", mp3_path])

def openai_transcribe(wav_path):
    with open(wav_path, "rb") as f:
        r = client.audio.transcriptions.create(model=ASR_MODEL, file=f)
    return (r.text or "").strip()

def openai_chat(user_text):
    r = client.chat.completions.create(
        model=CHAT_MODEL,
        messages=[
            {"role":"system","content":"Eres Aura Pro, un asistente amable y conciso. Responde en español de forma clara y breve."},
            {"role":"user","content": user_text}
        ]
    )
    return r.choices[0].message.content.strip()

def modo_reposo():
    led_verde(False); led_rojo(False)
    lcd_msg("", "")

# ====== LOOP PRINCIPAL ======
def main():
    ultimo_visto = time.time()
    en_modo_activo = False
    t_c, h = None, None
    ultimo_lcd = 0

    modo_reposo()
    while True:
        # Presencia
        dist = medir_distancia_cm()
        ahora = time.time()

        if dist < DIST_UMBRAL_CM:
            ultimo_visto = ahora
            if not en_modo_activo:
                en_modo_activo = True
                led_verde(True); led_rojo(False)
                # refrescar LCD inmediato
                t_c, h = leer_dht()
                actualizar_lcd_basico(t_c, h)
        else:
            if en_modo_activo and (ahora - ultimo_visto) > AUSENCIA_TIMEOUT_S:
                en_modo_activo = False
                modo_reposo()
                time.sleep(0.2)
                continue

        if not en_modo_activo:
            time.sleep(0.15)
            continue

    

        # === IA Voz a Voz automático ===
        # Señal de "escuchando": LED rojo ON mientras procesa
        led_verde(False); led_rojo(True)
        lcd_msg("IA: Escuchando", "Habla por favor")

        wav_path = os.path.join(TMP_DIR, "utter.wav")
        ok = grabar_utterance(wav_path)

        if ok:
            # Transcribir
            texto = ""
            try:
                texto = openai_transcribe(wav_path)
            except Exception:
                texto = ""

            if texto:
                # Mostrar breve lo entendido
                lcd_msg("Tú:", texto[:LCD_COLS])
                time.sleep(0.8)

                # Responder
                try:
                    respuesta = openai_chat(texto)
                except Exception:
                    respuesta = "Hubo un problema de conexión. Intentémoslo de nuevo."

                lcd_msg("Aura:", respuesta[:LCD_COLS])
                try:
                    tts_play(respuesta)
                except Exception:
                    time.sleep(0.6)

        # Vuelve a funciones básicas
        led_rojo(False); led_verde(True)
        actualizar_lcd_basico(t_c, h)
        time.sleep(0.05)

# ====== SAFE EXIT ======
if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            led_verde(False); led_rojo(False)
        except: pass
        try:
            lcd.clear()
        except: pass
        GPIO.cleanup()