import pathlib
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest
import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_enchainement_automix_uses_mixflow_when_available(monkeypatch, tmp_path):
    from tools import automix

    track_a = tmp_path / "alpha.wav"
    track_b = tmp_path / "beta.wav"
    track_a.write_bytes(b"RIFFdemoA")
    track_b.write_bytes(b"RIFFdemoB")

    monkeypatch.setattr(automix, "_RACINE", tmp_path)
    monkeypatch.setattr(
        automix,
        "_trouver_fichier_musique",
        lambda name: track_a if "alpha" in name else track_b,
    )

    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.json.return_value = {
        "preview_id": "abc12345ff",
        "preview_url": "/v1/previews/abc12345ff",
        "bpm_a": 122.0,
        "bpm_b": 124.0,
        "stretch_rate_b": 0.9839,
        "transition_sec": 15.7,
        "bars": 8,
        "selected_profile": "stems_unified (crit=0.88)",
        "stem_fallback_reason": None,
    }
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.content = b"RIFFrenderedwavdata"

    monkeypatch.setattr(automix.requests, "post", MagicMock(return_value=post_resp))
    monkeypatch.setattr(automix.requests, "get", MagicMock(return_value=get_resp))

    result = automix.enchainement_automix("alpha", "beta")

    assert "MixFlow AI (Stems Demucs + Critic)" in result
    assert "122.0 BPM" in result
    expected_out = tmp_path / "musique" / "mixes" / "mix_mixflow_alpha_to_beta_abc12345.wav"
    assert expected_out.is_file()
    assert expected_out.read_bytes() == b"RIFFrenderedwavdata"


def test_enchainement_automix_falls_back_locally_when_mixflow_offline(monkeypatch, tmp_path):
    from tools import automix

    track_a = tmp_path / "alpha.wav"
    track_b = tmp_path / "beta.wav"
    track_a.write_bytes(b"RIFFdemoA")
    track_b.write_bytes(b"RIFFdemoB")

    monkeypatch.setattr(automix, "_RACINE", tmp_path)
    monkeypatch.setattr(
        automix,
        "_trouver_fichier_musique",
        lambda name: track_a if "alpha" in name else track_b,
    )
    monkeypatch.setattr(
        automix.requests,
        "post",
        MagicMock(side_effect=requests.ConnectionError("Connection refused")),
    )

    fake_engine = MagicMock()
    fake_engine.charger_piste.side_effect = [
        {"nom": "alpha", "sr": 44100, "data": np.zeros((4410, 2), dtype=np.float32), "duree": 1.0},
        {"nom": "beta", "sr": 44100, "data": np.zeros((4410, 2), dtype=np.float32), "duree": 1.0},
    ]
    fake_engine.creer_enchainement_beatmatch.return_value = (
        np.zeros((4410, 2), dtype=np.float32),
        44100,
        {"technique": "BEATMATCH SYNC BLEND", "bpm_source_a": 120.0, "bpm_source_b": 120.0},
    )
    monkeypatch.setattr(automix, "_ENGINE", fake_engine)

    result = automix.enchainement_automix("alpha", "beta", technique="auto", nb_mesures=8)

    assert "BEATMATCH SYNC BLEND" in result
    assert "Repli local activé" in result
    assert (tmp_path / "musique" / "mixes" / "mix_beatmatch_8bars_alpha_to_beta.wav").is_file()


def test_dj_bridge_curate_status_ws_and_tts_duck(monkeypatch):
    from fastapi.testclient import TestClient
    from core import dj_bridge, gestes, llm, memoire, serveur, voix

    fake_provider = MagicMock()
    fake_provider.nom = "GroqTest"
    fake_provider.disponible.return_value = True
    bloc = llm.Bloc(
        type="text",
        text='```json\n{"orderedItemIds": ["t2", "fake_id", "t1"], "rationale": "Montée propre", "pairDirectives": [{"fromItemId": "t2", "toItemId": "t1", "mood": "club", "forceSafe": false, "lockedStrategy": "eq_transition", "note": "propre"}, {"fromItemId": "t2", "toItemId": "t1", "lockedStrategy": "invalid_strat"}]}\n```',
    )
    fake_provider.repondre.return_value = llm.Reponse("end_turn", [bloc])

    monkeypatch.setattr(dj_bridge, "llm", lambda: fake_provider)
    monkeypatch.setattr(memoire, "rechercher_fts", lambda *a, **k: [])

    client = TestClient(serveur.app(), base_url="http://127.0.0.1:8790", client=("127.0.0.1", 50000))

    st = client.get("/api/dj/status")
    assert st.status_code == 200
    assert st.json()["ok"] is True
    assert st.json()["llm_ready"] is True

    cur = client.post(
        "/api/dj/curate",
        json={
            "prompt": "Set progressif",
            "tracks": [
                {"itemId": "t1", "title": "Track 1", "artist": "Art1", "bpm": 120},
                {"itemId": "t2", "title": "Track 2", "artist": "Art2", "bpm": 122},
            ],
        },
    )
    assert cur.status_code == 200
    body = cur.json()
    assert body["orderedItemIds"] == ["t2", "t1"]
    assert body["pairDirectives"][0]["lockedStrategy"] == "eq_transition"
    assert body["pairDirectives"][1]["lockedStrategy"] is None

    # Refus explicite d'une requête venant d'un tunnel sans token
    assert client.get("/api/dj/status", headers={"x-forwarded-for": "8.8.8.8"}).status_code == 403

    events = []
    monkeypatch.setattr(voix, "_parleur", lambda txt: events.append(f"speak:{txt}"))
    published = []
    monkeypatch.setattr(dj_bridge, "publier_evenement_dj", lambda t, p=None: published.append((t, p)) or 1)
    voix.parler("Prochain morceau")
    assert events == ["speak:Prochain morceau"]
    assert published == [
        ("tts_duck", {"active": True}),
        ("tts_duck", {"active": False}),
    ]


def test_dj_bridge_websocket_and_gesture_broadcast(monkeypatch):
    from fastapi.testclient import TestClient
    from core import dj_bridge, gestes, serveur

    client = TestClient(serveur.app(), base_url="http://127.0.0.1:8790", client=("127.0.0.1", 50000))
    with client.websocket_connect("/ws/dj") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "dj_ready"
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

        # Vérifie que gestes._traiter publie le geste vers WS /ws/dj sans simuler de touche OS
        monkeypatch.setattr(gestes, "_DERNIER", 0.0)
        gestes._traiter("swipe_droite")
        evt = ws.receive_json()
        assert evt == {"type": "gesture", "gesture": "swipe_droite"}


def test_dj_playbook_diagnostics_and_keep_order():
    from core import dj_bridge

    # Grand écart BPM -> rupture Open Format (jamais de beatmatch long)
    rupture = dj_bridge.analyser_transition_dj(
        {"itemId": "a", "bpm": 90, "camelotKey": "8A", "vocalRatio": 0.1},
        {"itemId": "b", "bpm": 130, "camelotKey": "8A", "vocalRatio": 0.1},
    )
    assert rupture["regime"] == "open_format_rupture"
    assert "echo_out" in rupture["recommendedStrategies"]
    assert "beatmatch_blend" not in rupture["recommendedStrategies"]

    # Demi-temps 70 -> 140 BPM reconnu comme tempo compatible harmonique
    half_time = dj_bridge.analyser_transition_dj(
        {"itemId": "a", "bpm": 70, "camelotKey": "8A", "vocalRatio": 0.1},
        {"itemId": "b", "bpm": 140, "camelotKey": "9A", "vocalRatio": 0.1},
    )
    assert half_time["bpmDiffPct"] == 0.0
    assert half_time["regime"] == "harmonic_blend"

    # Double chant élevé -> protection vocale forcée
    vocal = dj_bridge.analyser_transition_dj(
        {"itemId": "a", "bpm": 122, "camelotKey": "8A", "vocalRatio": 0.65},
        {"itemId": "b", "bpm": 124, "camelotKey": "8A", "vocalRatio": 0.70},
    )
    assert vocal["regime"] == "vocal_protection"
    assert vocal["forceSafe"] is True
