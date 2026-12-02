"""ElevenLabs Text-to-Speech fürs Studio – mit allen Parametern, die die API pro Aufnahme annimmt.

Pro freigegebener Stimme (StudioVoice) speichert der Admin:
    Stimm-Einstellungen   stability, similarity (similarity_boost), style, speed, use_speaker_boost
    options (VoiceOptions) model_id, language_code, seed, apply_text_normalization,
                           apply_language_text_normalization, use_pvc_as_ivc,
                           pronunciation_dictionary_locators (max. 3), audio_effects, output_format
Pro Anfrage kommen previous_text / next_text dazu (Dialoge: Anschluss an den Satz davor/danach).

Ergebnisse werden auf der Platte zwischengespeichert (Schlüssel = komplette Anfrage), gleiche Anfragen
kosten kein zweites Mal Guthaben.
"""
import hashlib
import io
import json
import os
import time
import wave

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from app import audio

from .config import settings

API = "https://api.elevenlabs.io/v1"
OUTPUT_FORMATS = {
    "mp3_44100_128": "MP3 44,1 kHz 128 kbit/s (alle Tarife)",
    "mp3_44100_192": "MP3 44,1 kHz 192 kbit/s (ab Creator)",
    "pcm_44100": "WAV 44,1 kHz 16 Bit (ab Pro)",
    "pcm_48000": "WAV 48 kHz 16 Bit (ab Pro)",
}
NORMALIZATION = {"auto": "automatisch", "on": "immer (Zahlen, Abkürzungen ausschreiben)", "off": "aus"}
# Fallback, falls die Modell-Liste nicht von ElevenLabs geladen werden kann
KNOWN_MODELS = ["eleven_v4", "eleven_v4_turbo", "eleven_v3", "eleven_multilingual_v2", "eleven_turbo_v2_5",
                "eleven_flash_v2_5"]


class TtsError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class PronunciationLocator(BaseModel):
    pronunciation_dictionary_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    version_id: str | None = Field(None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class AudioEffects(BaseModel):
    filter_preset_id: str = Field("", max_length=64)
    distance: float = Field(0.0, ge=0, le=1)
    environment_id: str = Field("", max_length=64)
    background_noise_id: str = Field("", max_length=64)
    send_level: float = Field(1.0, ge=0, le=1)
    pan: float = Field(0.0, ge=-1, le=1)

    def active(self) -> bool:
        return bool(self.filter_preset_id or self.distance or self.environment_id or self.background_noise_id or self.pan)

    def stereo(self) -> bool:
        return bool((self.environment_id and self.send_level > 0) or self.pan)

    def payload(self) -> dict:
        out = {"distance": self.distance, "send_level": self.send_level, "pan": self.pan}
        for k in ("filter_preset_id", "environment_id", "background_noise_id"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        return out


class VoiceOptions(BaseModel):
    model_id: str = Field("", max_length=64, pattern=r"^[A-Za-z0-9_.-]*$")   # leer = ELEVENLABS_MODEL
    language_code: str = Field("", max_length=8, pattern=r"^([a-z]{2,3}(-[A-Za-z]{2,4})?)?$")
    use_speaker_boost: bool | None = None          # None = Einstellung der Stimme bei ElevenLabs
    seed: int | None = Field(None, ge=0, le=4294967295)
    apply_text_normalization: str = "auto"
    apply_language_text_normalization: bool = False  # laut ElevenLabs nur Japanisch, veraltet
    use_pvc_as_ivc: bool = False
    pronunciation_dictionaries: list[PronunciationLocator] = Field(default_factory=list, max_length=3)
    effects: AudioEffects = Field(default_factory=AudioEffects)
    output_format: str = "mp3_44100_128"

    @field_validator("apply_text_normalization")
    @classmethod
    def _norm(cls, v):
        if v not in NORMALIZATION:
            raise ValueError("Normalisierung: auto, on oder off")
        return v

    @field_validator("output_format")
    @classmethod
    def _fmt(cls, v):
        if v not in OUTPUT_FORMATS:
            raise ValueError("unbekanntes Ausgabeformat")
        return v

    @model_validator(mode="after")
    def _stereo_needs_mp3(self):
        if self.output_format.startswith("pcm_") and self.effects.stereo():
            raise ValueError("Hall und Panorama erzeugen Stereo – das geht nur mit MP3 als Ausgabeformat.")
        return self


def options_of(voice) -> VoiceOptions:
    try:
        return VoiceOptions.model_validate(voice.options or {})
    except ValueError:
        return VoiceOptions()


def model_of(voice) -> str:
    return options_of(voice).model_id or audio.MODEL


def build_request(voice, text: str, previous_text: str = "", next_text: str = "") -> tuple[str, dict, dict]:
    """→ (URL, Query-Parameter, JSON-Body) für POST /v1/text-to-speech/{voice_id}."""
    opt = options_of(voice)
    model = opt.model_id or audio.MODEL
    tags = audio.supports_audio_tags(model)
    prepared = audio.prepare_text(text, model)
    if not prepared:
        raise TtsError("Kein Text vorhanden.", 422)
    if len(prepared) > audio.MAX_TEXT_CHARS:
        raise TtsError(f"Der Text ist zu lang (max. {audio.MAX_TEXT_CHARS} Zeichen pro Aufnahme) – bitte aufteilen.", 422)
    vs = {"stability": round(min(max(voice.stability, 0), 1), 2),
          "similarity_boost": round(min(max(voice.similarity, 0), 1), 2)}
    if not tags:  # Modelle mit Regieanweisungen kennen nur Stability und Similarity (wie im Konfigurator)
        vs["style"] = round(min(max(voice.style, 0), 1), 2)
        vs["speed"] = round(min(max(voice.speed, 0.7), 1.2), 2)
        if opt.use_speaker_boost is not None:
            vs["use_speaker_boost"] = opt.use_speaker_boost
    body: dict = {"text": prepared, "model_id": model, "voice_settings": vs}
    if opt.language_code and model != "eleven_multilingual_v2":  # dort laut API nicht unterstützt
        body["language_code"] = opt.language_code
    if opt.seed is not None:
        body["seed"] = opt.seed
    if opt.apply_text_normalization != "auto":
        body["apply_text_normalization"] = opt.apply_text_normalization
    if opt.apply_language_text_normalization:
        body["apply_language_text_normalization"] = True
    if opt.use_pvc_as_ivc:
        body["use_pvc_as_ivc"] = True
    if opt.pronunciation_dictionaries:
        body["pronunciation_dictionary_locators"] = [d.model_dump(exclude_none=True) for d in opt.pronunciation_dictionaries]
    if opt.effects.active():
        body["audio_effects"] = opt.effects.payload()
    context = lambda t: audio.prepare_text(t, model)[:1000]  # noqa: E731
    if previous_text.strip():
        body["previous_text"] = context(previous_text)
    if next_text.strip():
        body["next_text"] = context(next_text)
    return f"{API}/text-to-speech/{voice.elevenlabs_voice_id}", {"output_format": opt.output_format}, body


def extension(voice) -> str:
    return ".wav" if options_of(voice).output_format.startswith("pcm_") else ".mp3"


def _pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm[: len(pcm) // 2 * 2])
    return buf.getvalue()


async def _post(url: str, params: dict, body: dict) -> httpx.Response:
    """Einzige Stelle mit Netzwerkzugriff (in Tests ersetzt)."""
    async with httpx.AsyncClient(timeout=90) as client:
        return await client.post(url, params=params, json=body,
                                 headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"], "accept": "*/*"})


async def synthesize(voice, text: str, previous_text: str = "", next_text: str = "") -> bytes:
    """Text → Audiodatei (MP3 oder WAV, je nach Ausgabeformat der Stimme)."""
    if not audio.tts_enabled():
        raise TtsError("Die KI-Stimme ist nicht eingerichtet (ELEVENLABS_API_KEY fehlt).", 503)
    url, params, body = build_request(voice, text, previous_text, next_text)
    key = hashlib.sha256(json.dumps([url, params, body], sort_keys=True).encode()).hexdigest()
    cache = settings.media_dir / "cache" / "tts" / (key + extension(voice))
    if cache.exists():
        return cache.read_bytes()
    try:
        r = await _post(url, params, body)
    except httpx.HTTPError as e:
        raise TtsError("ElevenLabs ist nicht erreichbar – bitte später erneut versuchen.") from e
    if r.status_code >= 400:
        raise _error(r)
    data = r.content
    fmt = params["output_format"]
    if fmt.startswith("pcm_"):
        data = _pcm_to_wav(data, int(fmt.split("_")[1]))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(data)
    return data


def _error(r: httpx.Response) -> TtsError:
    detail = ""
    try:
        d = r.json().get("detail")
        detail = d.get("message", "") if isinstance(d, dict) else (d[0].get("msg", "") if isinstance(d, list) and d else str(d or ""))
    except (ValueError, AttributeError, IndexError):
        pass
    if r.status_code == 401:
        return TtsError("ElevenLabs-Zugang ist falsch konfiguriert (API-Key).", 503)
    if r.status_code == 404:
        return TtsError(f"ElevenLabs kennt diese Stimme bzw. diesen Effekt/dieses Wörterbuch nicht. {detail}".strip(), 503)
    if r.status_code == 429:
        return TtsError("Die KI-Stimme ist gerade ausgelastet – bitte kurz warten.", 429)
    if r.status_code in (400, 403, 422):
        return TtsError(f"ElevenLabs hat die Einstellungen der Stimme abgelehnt (z. B. Ausgabeformat nicht im Tarif). {detail}".strip(), 422)
    return TtsError(f"Aufnahme konnte nicht erstellt werden. {detail}".strip())


# --------------------------------------------------------------------------- Auswahllisten für den Admin

_catalog_cache: dict[str, tuple[float, object]] = {}


def _cached_get(path: str, parse, force: bool = False):
    if not audio.tts_enabled():
        return parse(None)
    hit = _catalog_cache.get(path)
    if hit and not force and time.monotonic() - hit[0] < 300:
        return hit[1]
    try:
        r = httpx.get(f"{API}{path}", timeout=15, headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]})
        r.raise_for_status()
        value = parse(r.json())
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return parse(None)
    _catalog_cache[path] = (time.monotonic(), value)
    return value


def models(force: bool = False) -> list[str]:
    def parse(data):
        if not data:
            return list(KNOWN_MODELS)
        found = [m["model_id"] for m in data if m.get("can_do_text_to_speech")]
        return found or list(KNOWN_MODELS)
    return _cached_get("/models", parse, force)


def effects_catalog(force: bool = False) -> dict[str, list[dict]]:
    def parse(data):
        out = {"filter_presets": [], "environments": [], "background_noises": []}
        id_keys = {"filter_presets": "filter_preset_id", "environments": "environment_id",
                   "background_noises": "background_noise_id"}
        for group, id_key in id_keys.items():
            for e in (data or {}).get(group, []) or []:
                ident = e.get(id_key) or e.get("id")
                if ident:
                    out[group].append({"id": ident, "name": e.get("name") or ident, "description": e.get("description") or ""})
        return out
    return _cached_get("/audio-effects/catalog", parse, force)
