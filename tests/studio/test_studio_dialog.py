"""Alle ElevenLabs-Parameter pro Stimme und der Dialog-Assistent (Sprecher 1, Sprecher 2, Off)."""
import asyncio
import io
import json
import wave

import anthropic
import httpx
import numpy as np
import pytest

from app import ai as text_ai
from app import audio
from studio import ai, tts
from studio.models import StudioUser, StudioVoice

from .conftest import ADMIN, csrf_of, login


def _voice(sdb, name="Markus", vid="abc123", **opts):
    v = StudioVoice(name=name, elevenlabs_voice_id=vid, stability=0.4, similarity=0.8, style=0.3, speed=1.1,
                    options=tts.VoiceOptions.model_validate(opts).model_dump())
    sdb.add(v)
    sdb.commit()
    return v


@pytest.fixture()
def eleven(monkeypatch):
    """ElevenLabs-Attrappe: merkt sich jede Anfrage, liefert 1 s Ton (bei pcm_* rohe Samples)."""
    calls = []

    async def post(url, params, body):
        calls.append({"url": url, "params": params, "body": body})
        t = np.arange(48000) / 48000
        tone = (np.sin(2 * np.pi * 300 * t) * 0.3).astype(np.float32)
        if params["output_format"].startswith("pcm_"):
            return httpx.Response(200, content=(tone * 32767).astype("<i2").tobytes())
        return httpx.Response(200, content=audio.to_wav(tone))

    monkeypatch.setattr(tts, "_post", post)
    monkeypatch.setattr(tts.audio, "tts_enabled", lambda: True)
    monkeypatch.setattr(ai, "voice_enabled", lambda: True)
    ai._hits.clear()
    return calls


# --------------------------------------------------------------------------- Parameter pro Stimme

def test_request_contains_every_stored_parameter(sdb):
    v = _voice(sdb, model_id="eleven_turbo_v2_5", language_code="de", use_speaker_boost=False, seed=42,
               apply_text_normalization="on", apply_language_text_normalization=True, use_pvc_as_ivc=True,
               pronunciation_dictionaries=[{"pronunciation_dictionary_id": "dict1", "version_id": "v2"},
                                           {"pronunciation_dictionary_id": "dict2"}],
               effects={"filter_preset_id": "phone", "distance": 0.3, "environment_id": "hall", "send_level": 0.4,
                        "background_noise_id": "cafe", "pan": -0.5},
               output_format="mp3_44100_192")
    url, params, body = tts.build_request(v, "[excited] Hallo Welt", previous_text="Davor.", next_text="Danach.")
    assert url.endswith("/text-to-speech/abc123") and params == {"output_format": "mp3_44100_192"}
    assert body["model_id"] == "eleven_turbo_v2_5" and body["text"] == "Hallo Welt"  # Modell ohne Regieanweisungen
    assert body["voice_settings"] == {"stability": 0.4, "similarity_boost": 0.8, "style": 0.3, "speed": 1.1,
                                      "use_speaker_boost": False}
    assert (body["language_code"], body["seed"], body["apply_text_normalization"]) == ("de", 42, "on")
    assert body["apply_language_text_normalization"] is True and body["use_pvc_as_ivc"] is True
    assert body["pronunciation_dictionary_locators"] == [
        {"pronunciation_dictionary_id": "dict1", "version_id": "v2"}, {"pronunciation_dictionary_id": "dict2"}]
    assert body["audio_effects"] == {"filter_preset_id": "phone", "distance": 0.3, "environment_id": "hall",
                                     "background_noise_id": "cafe", "send_level": 0.4, "pan": -0.5}
    assert (body["previous_text"], body["next_text"]) == ("Davor.", "Danach.")


def test_defaults_send_only_what_is_set(sdb):
    v = _voice(sdb)
    _, params, body = tts.build_request(v, "Hallo")
    assert set(body) == {"text", "model_id", "voice_settings"} and params["output_format"] == "mp3_44100_128"


def test_model_rules(sdb):
    tag = _voice(sdb, model_id="eleven_v4", language_code="de", use_speaker_boost=True)
    _, _, body = tts.build_request(tag, "[excited] Hallo")
    assert body["text"] == "[excited] Hallo" and set(body["voice_settings"]) == {"stability", "similarity_boost"}
    assert body["language_code"] == "de"
    multi = _voice(sdb, name="M2", model_id="eleven_multilingual_v2", language_code="de")
    assert "language_code" not in tts.build_request(multi, "Hallo")[2]  # laut API dort nicht unterstützt


def test_option_validation():
    with pytest.raises(ValueError):
        tts.VoiceOptions.model_validate({"output_format": "pcm_48000", "effects": {"pan": 0.5}})
    with pytest.raises(ValueError):
        tts.VoiceOptions.model_validate({"apply_text_normalization": "vielleicht"})
    with pytest.raises(ValueError):
        tts.VoiceOptions.model_validate({"pronunciation_dictionaries": [{"pronunciation_dictionary_id": "a/../b"}]})
    with pytest.raises(ValueError):
        tts.VoiceOptions.model_validate({"seed": -1})


def test_pcm_becomes_wav_and_is_cached(sdb, eleven):
    v = _voice(sdb, output_format="pcm_48000")
    data = asyncio.run(tts.synthesize(v, "Hallo Welt"))
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getnframes()) == (48000, 1, 48000)
    assert tts.extension(v) == ".wav"
    asyncio.run(tts.synthesize(v, "Hallo Welt"))
    assert len(eleven) == 1  # zweites Mal aus dem Zwischenspeicher


def test_rejected_settings_message(sdb, monkeypatch):
    v = _voice(sdb, output_format="mp3_44100_192")
    monkeypatch.setattr(tts.audio, "tts_enabled", lambda: True)

    async def post(url, params, body):
        return httpx.Response(403, json={"detail": {"message": "Output format requires Creator tier"}})
    monkeypatch.setattr(tts, "_post", post)
    with pytest.raises(tts.TtsError) as e:
        asyncio.run(tts.synthesize(v, "Hallo nochmal"))
    assert e.value.status == 422 and "Creator" in str(e.value)


def test_admin_saves_all_parameters(sclient, sdb, monkeypatch):
    monkeypatch.setattr(tts, "models", lambda force=False: ["eleven_v4", "eleven_turbo_v2_5"])
    monkeypatch.setattr(tts, "effects_catalog", lambda force=False: {
        "filter_presets": [{"id": "phone", "name": "Telefon", "description": ""}], "environments": [], "background_noises": []})
    v = _voice(sdb)
    login(sclient, *ADMIN)
    page = sclient.get(f"/admin/voices/{v.id}").text
    assert "Telefon" in page and "pronunciation_dictionary_locators" in page
    form = {"name": "Markus", "voice_id": "abc123", "description": "warm", "stability": "0.35", "similarity": "0.9",
            "style": "0.2", "speed": "1.05", "sort": "2", "active": "1", "model_id": "eleven_turbo_v2_5",
            "language_code": "DE", "use_speaker_boost": "1", "seed": "7", "apply_text_normalization": "off",
            "use_pvc_as_ivc": "1", "dict_id_1": "firmen", "dict_version_1": "", "filter_preset_id": "phone",
            "distance": "0,2", "environment_id": "", "background_noise_id": "", "send_level": "1", "pan": "0",
            "output_format": "mp3_44100_192", "csrf": csrf_of(sclient, f"/admin/voices/{v.id}")}
    res = sclient.post(f"/admin/voices/{v.id}", data=form, follow_redirects=True)
    assert "gespeichert" in res.text
    sdb.refresh(v)
    o = v.options
    assert (v.stability, v.sort, o["model_id"], o["language_code"], o["seed"], o["use_speaker_boost"]) == \
        (0.35, 2, "eleven_turbo_v2_5", "de", 7, True)
    assert o["pronunciation_dictionaries"] == [{"pronunciation_dictionary_id": "firmen", "version_id": None}]
    assert o["effects"]["filter_preset_id"] == "phone" and o["effects"]["distance"] == 0.2
    bad = sclient.post(f"/admin/voices/{v.id}", data={**form, "output_format": "pcm_48000", "pan": "0.5",
                                                       "csrf": csrf_of(sclient, f"/admin/voices/{v.id}")})
    assert bad.status_code == 400 and "Stereo" in bad.text
    sdb.refresh(v)
    assert v.options["output_format"] == "mp3_44100_192"  # nichts überschrieben


def test_admin_voice_test_playback(sclient, sdb, eleven):
    v = _voice(sdb)
    login(sclient, *ADMIN)
    h = {"X-CSRF-Token": csrf_of(sclient, f"/admin/voices/{v.id}")}
    res = sclient.post(f"/admin/voices/{v.id}/test", json={"text": "Probe"}, headers=h)
    assert res.status_code == 200 and res.content[:4] == b"RIFF" and eleven[0]["body"]["text"] == "Probe"
    assert sclient.post(f"/admin/voices/{v.id}/test", json={"text": "Probe"}).status_code == 403  # ohne CSRF


# --------------------------------------------------------------------------- Dialog-Assistent

class _Resp:
    def __init__(self, payload, stop="end_turn"):
        self.stop_reason = stop
        self.content = [type("B", (), {"type": "text", "text": json.dumps(payload)})()]


class _FakeClaude:
    def __init__(self, payload, stop="end_turn", reject_fallback=False):
        self.calls, self.payload, self.stop, self.reject = [], payload, stop, reject_fallback
        outer = self

        class Messages:
            async def create(self, **kw):
                outer.calls.append(kw)
                if outer.reject and "fallbacks" in kw:
                    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
                    raise anthropic.BadRequestError("fallbacks beta not enabled",
                                                    response=httpx.Response(400, request=req), body=None)
                return _Resp(outer.payload, outer.stop)

        self.messages = Messages()
        self.beta = type("Beta", (), {"messages": Messages()})()


VARIANTS = {"variants": [
    {"title": "Küche", "lines": [{"role": "s1", "text": "Schatz, wo warst du?"}, {"role": "s2", "text": "[laughs] Beim Bäcker!"},
                                 {"role": "narrator", "text": "falsche Rolle"}, {"role": "off", "text": "Bäckerei Sonne – ab Samstag."}]},
    {"title": "Leer", "lines": []}]}


def _brief(**over):
    return {"occasion": "Eröffnung", "botschaft": "Neue Bäckerei", "seconds": 20, "characters": {"s1": "Mutter", "s2": "Sohn"},
            "with_off": True, **over}


def test_dialog_suggestions(sclient, monkeypatch):
    fake = _FakeClaude(VARIANTS)
    monkeypatch.setattr(text_ai, "_get_client", lambda: fake)
    monkeypatch.setattr(ai, "text_enabled", lambda: True)
    ai._hits.clear()
    login(sclient, *ADMIN)
    h = {"X-CSRF-Token": csrf_of(sclient, "/")}
    res = sclient.post("/api/ai/dialog", json=_brief(), headers=h)
    assert res.status_code == 200, res.text
    variants = res.json()["variants"]
    assert len(variants) == 1 and [l["role"] for l in variants[0]["lines"]] == ["s1", "s2", "off"]
    call = fake.calls[0]
    schema = call["output_config"]["format"]["schema"]
    role_enum = schema["properties"]["variants"]["items"]["properties"]["lines"]["items"]["properties"]["role"]["enum"]
    assert role_enum == ["s1", "s2", "off"] and call["fallbacks"] == "default"
    assert "Mutter" in call["messages"][0]["content"] and "<angaben>" in call["messages"][0]["content"]
    # ohne Off-Stimme
    sclient.post("/api/ai/dialog", json=_brief(with_off=False), headers=h)
    enum2 = fake.calls[1]["output_config"]["format"]["schema"]["properties"]["variants"]["items"]["properties"]["lines"]["items"]["properties"]["role"]["enum"]
    assert enum2 == ["s1", "s2"] and "keine Off-Stimme" in fake.calls[1]["messages"][0]["content"]


def test_dialog_fallback_retry_and_refusal(sclient, monkeypatch):
    monkeypatch.setattr(ai, "text_enabled", lambda: True)
    ai._hits.clear()
    login(sclient, *ADMIN)
    h = {"X-CSRF-Token": csrf_of(sclient, "/")}
    fake = _FakeClaude(VARIANTS, reject_fallback=True)
    monkeypatch.setattr(text_ai, "_get_client", lambda: fake)
    assert sclient.post("/api/ai/dialog", json=_brief(), headers=h).status_code == 200
    assert "fallbacks" in fake.calls[0] and "fallbacks" not in fake.calls[1]
    monkeypatch.setattr(text_ai, "_get_client", lambda: _FakeClaude({}, stop="refusal"))
    res = sclient.post("/api/ai/dialog", json=_brief(), headers=h)
    assert res.status_code == 422 and "Dialog" in res.json()["detail"]


def test_dialog_is_voiced_line_by_line(sclient, sdb, eleven):
    mama = _voice(sdb, "Anna", "va")
    kid = _voice(sdb, "Tim", "vb", output_format="pcm_44100")
    off = _voice(sdb, "Off-Sprecher", "vc")
    login(sclient, *ADMIN)
    h = {"X-CSRF-Token": csrf_of(sclient, "/")}
    lines = [{"role": "s1", "text": "Schatz, wo warst du?"}, {"role": "s2", "text": "Beim Bäcker!"},
             {"role": "off", "text": "Bäckerei Sonne."}]
    res = sclient.post("/api/ai/dialog/voice", headers=h, json={
        "lines": lines, "voices": {"s1": mama.id, "s2": kid.id, "off": off.id}, "names": {"s1": "Mutter", "s2": "Sohn"}})
    assert res.status_code == 201, res.text
    assets = res.json()["assets"]
    assert [a["role"] for a in assets] == ["s1", "s2", "off"]
    assert assets[0]["name"].startswith("01 Mutter – Schatz") and assets[1]["name"].endswith(".wav")
    assert assets[2]["name"].startswith("03 Off-Stimme")
    by_voice = {c["url"].rsplit("/", 1)[-1]: c["body"] for c in eleven}
    assert by_voice["vb"]["previous_text"] == "Schatz, wo warst du?" and by_voice["vb"]["next_text"] == "Bäckerei Sonne."
    assert "previous_text" not in by_voice["va"] and "next_text" not in by_voice["vc"]
    assert res.json()["usage"]["voice_chars"] == sum(len(l["text"]) for l in lines)
    assert all(a["origin"] == "ai" for a in sclient.get("/api/assets").json())


def test_dialog_voice_checks(sclient, sdb, eleven):
    v = _voice(sdb)
    login(sclient, *ADMIN)
    h = {"X-CSRF-Token": csrf_of(sclient, "/")}
    lines = [{"role": "s1", "text": "Hallo"}, {"role": "s2", "text": "Hi"}]
    res = sclient.post("/api/ai/dialog/voice", headers=h, json={"lines": lines, "voices": {"s1": v.id}})
    assert res.status_code == 422 and "Sprecher 2" in res.json()["detail"]
    user = sdb.query(StudioUser).filter_by(email=ADMIN[0]).one()
    user.tts_chars_month = 3
    sdb.commit()
    res = sclient.post("/api/ai/dialog/voice", headers=h, json={"lines": lines, "voices": {"s1": v.id, "s2": v.id}})
    assert res.status_code == 403 and eleven == []


def test_dialog_state_saved_with_project(sclient):
    login(sclient, *ADMIN)
    h = {"X-CSRF-Token": csrf_of(sclient, "/")}
    p = sclient.post("/api/projects", json={"name": "P"}, headers=h).json()
    assert p["data"]["dialog"]["roles"]["off"] == {"name": "", "voice_id": None}
    dialog = {"roles": {"s1": {"name": "Mutter", "voice_id": 3}, "s2": {"name": "Sohn", "voice_id": None}},
              "with_off": False, "gap_s": 0.4, "lines": [{"role": "s1", "text": "Hallo"}]}
    res = sclient.put(f"/api/projects/{p['id']}", json={"name": "P", "data": {**p["data"], "dialog": dialog}}, headers=h)
    assert res.status_code == 200
    saved = sclient.get(f"/api/projects/{p['id']}").json()["data"]["dialog"]
    assert saved["roles"]["s1"]["name"] == "Mutter" and saved["roles"]["off"]["voice_id"] is None and saved["gap_s"] == 0.4
    bad = {**dialog, "lines": [{"role": "erzähler", "text": "x"}]}
    assert sclient.put(f"/api/projects/{p['id']}", json={"name": "P", "data": {**p["data"], "dialog": bad}}, headers=h).status_code == 422
