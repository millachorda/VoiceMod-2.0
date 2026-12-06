"""VoiceMod 2.0 — cambiador de voz en tiempo real. Interfaz web (pywebview) + motor de audio en Python."""
import ctypes
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request

import numpy as np
import sounddevice as sd
import webview

from engine import AudioEngine, DEFAULT_PARAMS, load_wav, SR, AUDIO_EXT
from presets import PRESETS, META, CATEGORIES
from version import VERSION, REPO, SETUP_ASSET

from hotkeys import HotkeyManager, parse as parse_combo

APP_NAME = "VoiceMod 2.0"
FROZEN = getattr(sys, "frozen", False)
# HERE: archivos de la app (interfaz, icono). DATA: datos del usuario (en %APPDATA% si está instalada).
HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(os.environ.get("APPDATA", HERE), APP_NAME) if FROZEN else HERE
os.makedirs(DATA, exist_ok=True)
SOUNDS_DIR = os.path.join(DATA, "sonidos")
CONFIG = os.path.join(DATA, "config.json")
CUSTOM = os.path.join(DATA, "voces_personalizadas.json")
ICON = os.path.join(HERE, "icono.ico")

# Rango válido de cada parámetro (igual que los controles del laboratorio)
PARAM_RANGES = {
    "pitch": (-12, 12), "gate_db": (-80, -20), "ring_freq": (0, 1000), "ring_mix": (0, 1), "whisper": (0, 1),
    "drive": (0, 1), "bits": (3, 16), "downsample": (1, 16), "lowcut": (0, 2000), "highcut": (0, 16000),
    "tremolo_rate": (0, 20), "tremolo_depth": (0, 1), "echo_time": (0.01, 1), "echo_fb": (0, 0.9),
    "echo_mix": (0, 1), "reverb_size": (0.3, 0.97), "reverb_mix": (0, 1), "volume": (0, 3),
}

SOUND_EMOJI = {"bocina": "📯", "tada": "🎉", "fallo": "👎", "redoble": "🥁", "pitido": "🔔", "laser": "✨",
               "risa": "😂", "aplauso": "👏", "explosion": "💥", "pedo": "💨", "grito": "😱", "alarma": "🚨"}


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def make_default_sounds():
    """Crea unos efectos de sonido sintetizados la primera vez."""
    import wave
    os.makedirs(SOUNDS_DIR, exist_ok=True)
    if os.listdir(SOUNDS_DIR):
        return
    bundled = os.path.join(HERE, "sonidos")
    if FROZEN and os.path.isdir(bundled):
        for f in os.listdir(bundled):
            shutil.copy(os.path.join(bundled, f), SOUNDS_DIR)
        return
    t = lambda d: np.arange(int(SR * d)) / SR

    def save(name, a):
        a = np.clip(a / (np.max(np.abs(a)) + 1e-9) * 0.9, -1, 1)
        with wave.open(os.path.join(SOUNDS_DIR, name), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
            w.writeframes((a * 32767).astype(np.int16).tobytes())

    saw = lambda f, x: 2 * ((f * x) % 1) - 1
    x = t(1.2)
    save("bocina.wav", sum(saw(f, x) for f in (440, 554, 659)) * np.minimum(1, (1.2 - x) * 8))
    notes = [523, 659, 784, 1047]
    save("tada.wav", np.concatenate([np.sin(2 * np.pi * f * t(0.15)) * np.exp(-t(0.15) * 6) for f in notes[:-1]]
                                    + [np.sin(2 * np.pi * notes[-1] * t(0.8)) * np.exp(-t(0.8) * 3)]))
    x = t(0.5)
    save("fallo.wav", np.concatenate([saw(f, x) * np.exp(-x * 2) for f in (392, 370, 349)]
                                     + [saw(330, t(1.0)) * np.exp(-t(1.0) * 1.5)]))
    x = t(2.0)
    rng = np.random.default_rng(1)
    save("redoble.wav", rng.standard_normal(len(x)) * (0.5 + 0.5 * np.sin(2 * np.pi * 18 * x)) * np.minimum(1, x * 2))
    save("pitido.wav", np.sin(2 * np.pi * 1000 * t(0.25)))
    x = t(1.0)
    save("laser.wav", np.sin(2 * np.pi * np.cumsum(2000 * np.exp(-x * 4) + 200) / SR) * np.exp(-x * 3))


def parse_ver(v):
    try:
        return tuple(int(x) for x in v.split("."))
    except Exception:
        return (0,)


def art_name(name):
    """Nombre de archivo seguro para una imagen generada."""
    import hashlib
    return hashlib.md5(("v2" + name).encode("utf-8")).hexdigest()[:12]


def is_cable(n):
    n = n.lower()
    return any(k in n for k in ("cable", "virtual", "vb-audio", "voicemeeter"))


class Api:
    """Métodos llamados desde JavaScript (window.pywebview.api.*)."""

    def __init__(self):
        self._window = None
        self._eng = AudioEngine()
        self.cfg = load_json(CONFIG, {})
        self.custom = load_json(CUSTOM, {})
        self.current = self.cfg.get("voz", "Normal")
        self.params = {}
        self.cache = {}
        self.test_state = ""
        self.notice = None
        self._eng.sound_volume = self.cfg.get("vol_sonidos", 0.8)
        self._eng.sounds_to_mic = self.cfg.get("sonidos_al_micro", True)
        self._eng.monitor_on = self.cfg.get("escucharme", False)
        self._select(self.current)
        self._hotkeys()

    # ---------- datos ----------
    def _voices(self):
        out = []
        for i, name in enumerate(PRESETS):
            cat, emoji, c1, c2, desc = META.get(name, ("Humanas", "🎙️", "#444", "#222", ""))
            out.append(dict(name=name, cat=cat, emoji=emoji, c1=c1, c2=c2, desc=desc,
                            img=f"img/voces/{i:02d}.jpg", custom=False))
        for name in self.custom:
            fn = art_name(name) + ".jpg"
            path = os.path.join(HERE, "ui", "img", "personal", fn)
            if not os.path.exists(path):
                try:
                    import make_art; make_art.custom_art(path, name)
                except Exception:
                    pass
            out.append(dict(name=f"★ {name}", cat="Mis voces", emoji="🎛️", c1="#8b5cf6", c2="#06b6d4",
                            desc="Voz personalizada", img=f"img/personal/{fn}" if os.path.exists(path) else None, custom=True))
        return out

    def _sounds(self):
        files = sorted(f for f in os.listdir(SOUNDS_DIR) if f.lower().endswith(AUDIO_EXT))
        self.sound_files = files
        credits = load_json(os.path.join(SOUNDS_DIR, "creditos.json"), {})
        res = []
        for f in files:
            base = os.path.splitext(f)[0]
            emo = next((e for k, e in SOUND_EMOJI.items() if k in base.lower()), "🔊")
            fn = art_name(base) + ".jpg"
            path = os.path.join(HERE, "ui", "img", "sonidos", fn)
            if not os.path.exists(path):
                try:
                    import make_art; make_art.sound_art(path, base, emo)
                except Exception:
                    pass
            c = credits.get(f)
            res.append(dict(file=f, name=base.replace("_", " ").capitalize(), emoji=emo,
                            img=f"img/sonidos/{fn}" if os.path.exists(path) else None,
                            credit=f"{c['title']} · {c['creator']} · {c['license']}" if c else None))
        return res

    def init(self):
        apis = [a["name"] for a in sd.query_hostapis()]
        api = self.cfg.get("api", "MME")
        if api not in apis:
            api = apis[0]
        return dict(voices=self._voices(), categories=CATEGORIES + ["Mis voces"], sounds=self._sounds(),
                    params=self.params, defaults=DEFAULT_PARAMS, current=self.current, apis=apis, api=api,
                    devices=self.devices(api), cfg=self.cfg, favs=self.cfg.get("favoritas", []),
                    toggles=self._toggles(), sfx_volume=self._eng.sound_volume, hotkeys=True, binds=self._binds())

    def devices(self, api):
        apis = sd.query_hostapis()
        idx = next(i for i, a in enumerate(apis) if a["name"] == api)
        devs = sd.query_devices()
        ins = [dict(id=i, name=d["name"]) for i, d in enumerate(devs) if d["hostapi"] == idx and d["max_input_channels"] > 0]
        outs = [dict(id=i, name=d["name"]) for i, d in enumerate(devs) if d["hostapi"] == idx and d["max_output_channels"] > 0]
        mons = [dict(id=i, name=d["name"]) for i, d in enumerate(devs) if d["hostapi"] == idx and d["max_output_channels"] > 0 and not is_cable(d["name"])]

        def pick(lst, saved, hint):
            names = [d["name"] for d in lst]
            if saved in names:
                return saved
            good = [n for n in names if hint(n)]
            return good[0] if good else (names[0] if names else "")
        normal = lambda n: not is_cable(n) and "asignador" not in n.lower() and "mapper" not in n.lower()
        return dict(inputs=ins, outputs=outs, monitors=mons,
                    sel_in=pick(ins, self.cfg.get("entrada"), normal),
                    sel_out=pick(outs, self.cfg.get("salida"), is_cable),
                    sel_mon=pick(mons, self.cfg.get("escuchar"), normal),
                    has_cable=any(is_cable(d["name"]) for d in outs))

    def _toggles(self):
        return dict(enabled=self._eng.proc.enabled, muted=self._eng.proc.muted,
                    monitor=self._eng.monitor_on, sfx_to_mic=self._eng.sounds_to_mic)

    def _dev_id(self, api, kind, name):
        d = self.devices(api)
        return next((x["id"] for x in d[kind] if x["name"] == name), None)

    # ---------- motor ----------
    def start(self, api, entrada, salida, escuchar):
        self.cfg.update(api=api, entrada=entrada, salida=salida, escuchar=escuchar)
        self._save_cfg()
        try:
            i = self._dev_id(api, "inputs", entrada)
            o = self._dev_id(api, "outputs", salida)
            m = self._dev_id(api, "monitors", escuchar) if self._eng.monitor_on else None
            self._eng.start(i, o, m)
            return dict(ok=True)
        except Exception as e:
            self._eng.stop()
            return dict(ok=False, error=str(e))

    def stop(self):
        self._eng.stop()
        return True

    def toggle(self, key, value):
        value = bool(value)
        if key == "enabled":
            self._eng.proc.enabled = value
        elif key == "muted":
            self._eng.proc.muted = value
        elif key == "sfx_to_mic":
            self._eng.sounds_to_mic = value
            self.cfg["sonidos_al_micro"] = value
        elif key == "monitor":
            self._eng.monitor_on = value
            self.cfg["escucharme"] = value
            if self._eng.running:
                try:
                    mid = self._dev_id(self.cfg.get("api", "MME"), "monitors", self.cfg.get("escuchar")) if value else None
                    self._eng.set_monitor_device(mid)
                except Exception as e:
                    return dict(ok=False, error=str(e))
        self._save_cfg()
        return dict(ok=True, toggles=self._toggles())

    # ---------- voces ----------
    def _voice_params(self, name):
        if name.startswith("★ "):
            return self.custom.get(name[2:])
        return PRESETS.get(name)

    def _select(self, name):
        p = self._voice_params(name)
        if p is None:
            name, p = "Normal", {}
        self.current = name
        self.params = dict(DEFAULT_PARAMS); self.params.update(p)
        self._eng.proc.set_params(self.params)
        self.cfg["voz"] = name

    def voice(self, name):
        self._select(name)
        self._save_cfg()
        return dict(current=self.current, params=self.params)

    def random_voice(self):
        return self.voice(random.choice([v["name"] for v in self._voices() if v["name"] != self.current]))

    def param(self, key, value):
        self.params[key] = float(value)
        self._eng.proc.set_params(self.params)
        return True

    def save_custom(self, name):
        name = name.strip()[:40]
        if not name:
            return None
        self.custom[name] = dict(self.params)
        save_json(CUSTOM, self.custom)
        self._select(f"★ {name}")
        return dict(voices=self._voices(), current=self.current, params=self.params)

    def delete_custom(self, name):
        if name.startswith("★ "):
            self.custom.pop(name[2:], None)
            save_json(CUSTOM, self.custom)
            if self.current == name:
                self._select("Normal")
        return dict(voices=self._voices(), current=self.current, params=self.params)

    def set_favs(self, favs):
        self.cfg["favoritas"] = favs
        self._save_cfg()
        return True

    def test_voice(self, seconds=4):
        if not self._eng.running:
            return dict(ok=False, error="Primero pulsa INICIAR")
        if self.test_state:
            return dict(ok=False, error="Ya hay una prueba en curso")
        mid = self._dev_id(self.cfg.get("api", "MME"), "monitors", self.cfg.get("escuchar"))

        def run():
            try:
                self.test_state = "grabando"
                self._eng.rec_target = 0
                import time
                threading.Timer(seconds, lambda: setattr(self, "test_state", "reproduciendo")).start()
                self._eng.test_voice(seconds, mid, dict(self.params))
            finally:
                self.test_state = ""
        threading.Thread(target=run, daemon=True).start()
        return dict(ok=True)

    # ---------- soundboard ----------
    def play(self, f):
        if f not in self.cache:
            try:
                self.cache[f] = load_wav(os.path.join(SOUNDS_DIR, f))
            except Exception as e:
                return dict(ok=False, error=f"No se pudo cargar {f}: {e}")
        if not self._eng.running:
            return dict(ok=False, error="Pulsa INICIAR para que suenen los efectos")
        self._eng.play(self.cache[f])
        return dict(ok=True)

    def stop_sounds(self):
        self._eng.stop_sounds()
        return True

    # ---------- sonidos de la comunidad (Openverse: Freesound y otras fuentes con licencia libre) ----------
    COMMUNITY_API = "https://api.openverse.org/v1/audio/"

    def community_search(self, q, page=1):
        from urllib.parse import urlencode
        q = (q or "").strip()[:80] or "funny"
        url = self.COMMUNITY_API + "?" + urlencode(dict(q=q, page=int(page), page_size=20, length="shortest"))
        try:
            with self._http(url, timeout=12, accept="application/json") as r:
                data = json.load(r)
        except Exception as e:
            return dict(ok=False, error=f"No se pudo conectar con la comunidad: {e}")
        self._community = getattr(self, "_community", {})
        credits = load_json(os.path.join(SOUNDS_DIR, "creditos.json"), {})
        added = {c.get("id") for c in credits.values()}
        out = []
        for it in data.get("results", []):
            if not it.get("url", "").startswith("https://"):
                continue
            lic = (it.get("license") or "").upper()
            lic = "CC0" if lic == "CC0" else f"CC {lic} {it.get('license_version') or ''}".strip()
            item = dict(id=it["id"], title=(it.get("title") or "Sin título")[:70], creator=it.get("creator") or "Anónimo",
                        license=lic, license_url=it.get("license_url"), page=it.get("foreign_landing_url"),
                        duration=round((it.get("duration") or 0) / 1000, 1), preview=it["url"],
                        ext=(it.get("filetype") or "mp3").lower(), source=it.get("source") or "", added=it["id"] in added)
            self._community[it["id"]] = item
            out.append(item)
        return dict(ok=True, results=out, total=data.get("result_count", 0), page=int(page),
                    pages=data.get("page_count", 1))

    def community_add(self, sid):
        """Descarga un sonido de la comunidad al soundboard y guarda su autoría y licencia."""
        it = getattr(self, "_community", {}).get(sid)
        if not it:
            return dict(ok=False, error="Sonido no encontrado, vuelve a buscar")
        ext = it["ext"] if it["ext"] in ("mp3", "ogg", "wav", "flac") else "mp3"
        title = re.sub(r"\.(wav|mp3|ogg|flac|aif+|m4a)$", "", it["title"].strip(), flags=re.I)
        safe = "".join(c if c.isalnum() or c in " -_" else " " for c in title).strip()
        base = "_".join(safe.lower().split())[:40] or "sonido"
        dest = os.path.join(SOUNDS_DIR, f"{base}.{ext}")
        n = 2
        while os.path.exists(dest):
            dest = os.path.join(SOUNDS_DIR, f"{base}_{n}.{ext}"); n += 1
        try:
            with self._http(it["preview"], timeout=30, accept="*/*") as r:
                if int(r.headers.get("Content-Length") or 0) > 15 * 1024 * 1024:
                    return dict(ok=False, error="El sonido es demasiado grande (más de 15 MB)")
                data = r.read(15 * 1024 * 1024 + 1)
            if len(data) > 15 * 1024 * 1024:
                return dict(ok=False, error="El sonido es demasiado grande (más de 15 MB)")
            with open(dest, "wb") as f:
                f.write(data)
            load_wav(dest)  # comprueba que se puede reproducir
        except Exception as e:
            if os.path.exists(dest):
                os.remove(dest)
            return dict(ok=False, error=f"No se pudo descargar: {e}")
        cpath = os.path.join(SOUNDS_DIR, "creditos.json")
        credits = load_json(cpath, {})
        credits[os.path.basename(dest)] = dict(id=sid, title=it["title"], creator=it["creator"],
                                               license=it["license"], license_url=it["license_url"], page=it["page"])
        save_json(cpath, credits)
        return dict(ok=True, file=os.path.basename(dest), sounds=self._sounds())

    # ---------- voces de la comunidad (galería en el repositorio de GitHub + códigos para compartir) ----------
    VOICES_URL = f"https://raw.githubusercontent.com/{REPO}/main/comunidad/voces.json"

    @staticmethod
    def _clean_params(p):
        """Solo parámetros conocidos, numéricos y dentro de su rango."""
        out = {}
        for k, (lo, hi) in PARAM_RANGES.items():
            if k in p:
                try:
                    out[k] = min(hi, max(lo, float(p[k])))
                except (TypeError, ValueError):
                    pass
        return out

    def _unique_name(self, name):
        name = (name or "Voz").strip()[:40] or "Voz"
        base, n = name, 2
        while name in self.custom or name in PRESETS:
            name = f"{base} {n}"; n += 1
        return name

    def community_voices(self):
        try:
            with self._http(self.VOICES_URL, timeout=12, accept="application/json") as r:
                data = json.load(r)
        except Exception as e:
            return dict(ok=False, error=f"No se pudo cargar la galería: {e}")
        installed = {v.get("_community") for v in self.custom.values() if isinstance(v, dict)}
        self._gallery = {}
        out = []
        for v in data.get("voices", [])[:500]:
            vid = str(v.get("id", ""))[:60]
            if not vid:
                continue
            item = dict(id=vid, name=str(v.get("name", "Voz"))[:40], author=str(v.get("author", "Anónimo"))[:40],
                        emoji=str(v.get("emoji", "🎛️"))[:4], c1=str(v.get("c1", "#8b5cf6"))[:9], c2=str(v.get("c2", "#06b6d4"))[:9],
                        desc=str(v.get("desc", ""))[:120], params=self._clean_params(v.get("params", {})),
                        installed=vid in installed)
            self._gallery[vid] = item
            out.append(item)
        return dict(ok=True, voices=out)

    def install_voice(self, vid):
        v = getattr(self, "_gallery", {}).get(vid)
        if not v:
            return dict(ok=False, error="Voz no encontrada, recarga la galería")
        name = self._unique_name(v["name"])
        p = dict(DEFAULT_PARAMS); p.update(v["params"]); p["_community"] = vid
        self.custom[name] = p
        save_json(CUSTOM, self.custom)
        self._select(f"★ {name}")
        return dict(ok=True, name=f"★ {name}", voices=self._voices(), current=self.current, params=self.params)

    def share_code(self):
        """Código de texto con la voz actual, para mandarlo a un amigo o proponerlo a la galería."""
        import base64
        name = self.current[2:] if self.current.startswith("★ ") else self.current
        payload = dict(n=name, p={k: round(v, 3) for k, v in self._clean_params(self.params).items() if v != DEFAULT_PARAMS[k]})
        code = "VM2:" + base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        from urllib.parse import urlencode
        body = (f"**Nombre:** {name}\n**Descripción:** (cuéntanos cómo suena)\n\n**Código:**\n```\n{code}\n```\n")
        issue = f"https://github.com/{REPO}/issues/new?" + urlencode(dict(title=f"Nueva voz: {name}", labels="voz-comunidad", body=body))
        return dict(code=code, name=name, issue=issue)

    def import_code(self, code):
        import base64
        code = (code or "").strip()
        if not code.startswith("VM2:"):
            return dict(ok=False, error="Eso no es un código de VoiceMod 2.0 (empiezan por VM2:)")
        try:
            raw = code[4:]
            data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            params = self._clean_params(data.get("p", {}))
        except Exception:
            return dict(ok=False, error="El código está incompleto o dañado")
        name = self._unique_name(str(data.get("n", "Voz importada")))
        p = dict(DEFAULT_PARAMS); p.update(params)
        self.custom[name] = p
        save_json(CUSTOM, self.custom)
        self._select(f"★ {name}")
        return dict(ok=True, name=f"★ {name}", voices=self._voices(), current=self.current, params=self.params)

    def sfx_volume(self, v):
        self._eng.sound_volume = float(v)
        self.cfg["vol_sonidos"] = float(v)
        return True

    def add_sounds(self):
        paths = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True,
                                               file_types=("Audio (*.wav;*.mp3;*.ogg;*.flac)",))
        for p in paths or []:
            shutil.copy(p, SOUNDS_DIR)
        return self._sounds()

    def delete_sound(self, f):
        try:
            os.remove(os.path.join(SOUNDS_DIR, os.path.basename(f)))
            cpath = os.path.join(SOUNDS_DIR, "creditos.json")
            credits = load_json(cpath, {})
            if credits.pop(os.path.basename(f), None) is not None:
                save_json(cpath, credits)
            self.cache.pop(f, None)
        except Exception:
            pass
        return self._sounds()

    def open_folder(self):
        os.startfile(SOUNDS_DIR)
        return True

    def open_url(self, url):
        if url.startswith("https://"):
            os.startfile(url)
        return True

    # ---------- actualizaciones (Releases de GitHub) ----------
    def _http(self, url, timeout=8, accept="application/vnd.github+json"):
        req = urllib.request.Request(url, headers={"User-Agent": f"VoiceMod2/{VERSION}", "Accept": accept})
        return urllib.request.urlopen(req, timeout=timeout)

    def check_update(self):
        """Mira la última release del repositorio público."""
        try:
            with self._http(f"https://api.github.com/repos/{REPO}/releases/latest") as r:
                rel = json.load(r)
            tag = rel.get("tag_name", "")
            latest = tag.lstrip("vV")
            asset = next((a["browser_download_url"] for a in rel.get("assets", []) if a["name"] == SETUP_ASSET), None)
            newer = parse_ver(latest) > parse_ver(VERSION)
            self.update_info = dict(version=latest, url=asset, notes=(rel.get("body") or "")[:1500]) if newer and asset else None
            return dict(ok=True, current=VERSION, latest=latest, available=bool(self.update_info),
                        notes=self.update_info["notes"] if self.update_info else "")
        except Exception as e:
            return dict(ok=False, current=VERSION, error=str(e))

    def install_update(self):
        info = getattr(self, "update_info", None)
        if not info:
            return dict(ok=False, error="No hay ninguna actualización pendiente")
        if not FROZEN:
            return dict(ok=False, error="Estás ejecutando el código fuente: usa git pull para actualizar")

        def run():
            try:
                dest = os.path.join(tempfile.gettempdir(), SETUP_ASSET)
                self.update_progress = 0.0
                with self._http(info["url"], timeout=30) as r, open(dest + ".part", "wb") as f:
                    total = int(r.headers.get("Content-Length") or 0)
                    done = 0
                    while chunk := r.read(1 << 16):
                        f.write(chunk); done += len(chunk)
                        if total:
                            self.update_progress = done / total
                with open(dest + ".part", "rb") as f:
                    if f.read(2) != b"MZ":
                        raise ValueError("La descarga no es un instalador válido")
                os.replace(dest + ".part", dest)
                self.update_progress = 1.0
                # El instalador cierra esta app, se instala encima y la vuelve a abrir
                subprocess.Popen([dest, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"])
                self.shutdown()
                os._exit(0)
            except Exception as e:
                self.update_progress = None
                self.notice = "Error al actualizar: " + str(e)
        threading.Thread(target=run, daemon=True).start()
        return dict(ok=True)

    def app_info(self):
        return dict(version=VERSION, repo=f"https://github.com/{REPO}", data=DATA, installed=FROZEN)

    # ---------- estado (lo consulta la interfaz ~25 veces/s) ----------
    def state(self):
        lv = lambda x: max(0.0, min(1.0, (20 * np.log10(x + 1e-9) + 60) / 60))
        run = self._eng.running
        n, self.notice = self.notice, None
        return dict(running=run, inp=lv(self._eng.in_level) if run else 0, out=lv(self._eng.out_level) if run else 0,
                    spec=self._eng.spectrum(32) if run else [0] * 32, current=self.current,
                    toggles=self._toggles(), test=self.test_state, playing=len(self._eng.sounds), notice=n,
                    update=getattr(self, "update_progress", None))

    # ---------- atajos ----------
    # Sin atajos por defecto: el usuario asigna los suyos. Se guardan en config.json -> "atajos".
    # Claves: "action:<id>", "voice:<nombre>", "sound:<archivo>"
    ACTIONS = {
        "power": "Iniciar / detener el motor",
        "enabled": "Activar / desactivar el efecto",
        "muted": "Silenciar el micrófono",
        "monitor": "Escucharme",
        "random": "Voz aleatoria",
        "stop_sounds": "Parar todos los sonidos",
    }

    def _binds(self):
        return self.cfg.setdefault("atajos", {})

    def _run_bind(self, target):
        kind, _, arg = target.partition(":")
        if kind == "voice":
            if self._voice_params(arg) is not None:
                self._select(arg); self.notice = f"Voz: {arg}"
        elif kind == "sound":
            r = self.play(arg)
            if not r["ok"]:
                self.notice = r["error"]
        elif arg == "power":
            if self._eng.running:
                self.stop(); self.notice = "Motor detenido"
            else:
                c = self.cfg
                r = self.start(c.get("api", "MME"), c.get("entrada"), c.get("salida"), c.get("escuchar"))
                self.notice = "Motor en marcha" if r["ok"] else "No se pudo iniciar: " + r["error"]
        elif arg == "random":
            self.random_voice(); self.notice = f"Voz: {self.current}"
        elif arg == "stop_sounds":
            self._eng.stop_sounds()
        elif arg in ("enabled", "muted", "monitor"):
            cur = self._toggles()[arg]
            self.toggle(arg, not cur)
            labels = {"enabled": "Efecto", "muted": "Micrófono silenciado", "monitor": "Escucharme"}
            self.notice = f"{labels[arg]}: {'sí' if not cur else 'no'}"

    def _hotkeys(self):
        """Registra en Windows todos los atajos guardados. Devuelve los que no se pudieron registrar."""
        if not hasattr(self, "_hk"):
            self._hk = HotkeyManager()
        binds = {combo: (lambda t=target: self._run_bind(t)) for target, combo in self._binds().items()}
        return self._hk.set_all(binds)

    def hotkeys(self):
        return dict(available=True, binds=self._binds(),
                    actions=[dict(id=k, label=v) for k, v in self.ACTIONS.items()])

    def set_hotkey(self, target, combo):
        combo = combo.lower()
        try:
            parse_combo(combo)
        except ValueError as e:
            return dict(ok=False, error=str(e), binds=self._binds())
        b = self._binds()
        old = dict(b)
        for k in [k for k, v in b.items() if v == combo]:
            b.pop(k)  # una combinación solo puede tener una función
        b[target] = combo
        failed = self._hotkeys()
        if combo in failed:  # la tiene cogida otra aplicación o Windows
            b.clear(); b.update(old); self._hotkeys()
            return dict(ok=False, error=f"{combo.upper()} ya la usa otra aplicación o Windows. Prueba otra.", binds=b)
        self._save_cfg()
        return dict(ok=True, binds=b)

    def clear_hotkey(self, target):
        self._binds().pop(target, None)
        self._save_cfg(); self._hotkeys()
        return self._binds()

    def _save_cfg(self):
        save_json(CONFIG, self.cfg)

    def shutdown(self):
        self._save_cfg()
        self._eng.stop()
        if hasattr(self, "_hk"):
            self._hk.stop()


def style_window(window):
    """Icono de la ventana y barra de título oscura (Windows 11)."""
    try:
        import clr
        clr.AddReference("System.Drawing")
        from System.Drawing import Icon
        from System import Action
        form = window.native

        def apply():
            form.Icon = Icon(ICON)
            hwnd = form.Handle.ToInt64()
            dwm = ctypes.windll.dwmapi
            on = ctypes.c_int(1)
            dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 20, ctypes.byref(on), 4)  # modo oscuro
            color = ctypes.c_int(0x00140E0D)  # BGR de #0d0e14
            dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 35, ctypes.byref(color), 4)
        form.Invoke(Action(apply))
    except Exception as e:
        print("No se pudo aplicar el estilo de ventana:", e)


def main():
    make_default_sounds()
    try:  # icono propio en la barra de tareas en vez del de Python
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VoiceMod2.App")
    except Exception:
        pass
    api = Api()
    window = webview.create_window(APP_NAME, url=os.path.join(HERE, "ui", "index.html"), js_api=api,
                                   width=1320, height=840, min_size=(1080, 700), background_color="#0d0e14")
    api._window = window
    window.events.shown += lambda: style_window(window)
    window.events.closed += api.shutdown
    webview.start(http_server=True, icon=ICON)


if __name__ == "__main__":
    main()
