"""Outil AutoMix Pro pour RIOT / Kéranos (Pilotage MixFlow AI + repli local).

Connecte RIOT au moteur MixFlow Audio Intelligence (:18080, Demucs 4 stems +
TransitionCritic + Self-Play) avec repli automatique transparent vers
AutoMixEngine / DJRoutineEngine local si le serveur MixFlow est hors ligne.
"""
import logging
import os
from pathlib import Path
from urllib.parse import urljoin
import wave
import numpy as np
import requests
from core.config import reglage
from core.registre import outil
from musique.automix_engine import AutoMixEngine
from musique.dj_routine_engine import DJRoutineEngine

LOG = logging.getLogger("riot.automix")
_RACINE = Path(__file__).resolve().parent.parent
_ENGINE = AutoMixEngine()
_DJ_ENGINE = DJRoutineEngine()
_DEFAULT_MIXFLOW_URL = "http://127.0.0.1:18080"


def _mixflow_base_url() -> str:
    url = str(reglage("mixflow.url", "") or os.environ.get("MIXFLOW_API_URL", "") or _DEFAULT_MIXFLOW_URL).strip()
    return url.rstrip("/")


def _tenter_mixflow_render(
    f_a: Path,
    f_b: Path,
    nb_mesures: int,
    dossier_sorties: Path,
) -> tuple[str | None, str | None]:
    """Tente un rendu AutoMix via le backend MixFlow (:18080).

    Retourne (reponse_texte, None) si succès, ou (None, raison_repli) si indisponible.
    """
    base = _mixflow_base_url()
    bars = max(2, min(32, int(nb_mesures or 8)))
    try:
        with f_a.open("rb") as fa, f_b.open("rb") as fb:
            resp = requests.post(
                f"{base}/v1/render-preview",
                params={"bars": bars, "max_stretch": 0.08, "use_stems": "true"},
                files={
                    "track_a": (f_a.name, fa, "application/octet-stream"),
                    "track_b": (f_b.name, fb, "application/octet-stream"),
                },
                timeout=(3.0, 180.0),
            )
        if not resp.ok:
            raison = f"MixFlow HTTP {resp.status_code}"
            LOG.warning("Repli local automix (%s): %s", raison, resp.text[:200])
            return None, raison
        payload = resp.json()
        preview_url = str(payload.get("preview_url") or "").strip()
        preview_id = str(payload.get("preview_id") or "mixflow").strip()
        if not preview_url:
            return None, "MixFlow preview_url absent"

        wav_url = urljoin(f"{base}/", preview_url.lstrip("/"))
        wav_resp = requests.get(wav_url, timeout=(3.0, 30.0))
        if not wav_resp.ok or not wav_resp.content:
            return None, f"Téléchargement WAV MixFlow échoué (HTTP {wav_resp.status_code})"

        nom_out = f"mix_mixflow_{f_a.stem[:12]}_to_{f_b.stem[:12]}_{preview_id[:8]}.wav"
        out_file = dossier_sorties / nom_out
        out_file.write_bytes(wav_resp.content)

        stem_fallback = payload.get("stem_fallback_reason")
        mode_str = "MixFlow AI (Stems Demucs + Critic)" if not stem_fallback else f"MixFlow AI (Repli DSP: {stem_fallback})"
        return (
            f"[DJ MIX] **Mix généré via {mode_str} !**\n\n"
            f"- **Piste 1** : {f_a.stem} ({payload.get('bpm_a', '?')} BPM)\n"
            f"- **Piste 2** : {f_b.stem} ({payload.get('bpm_b', '?')} BPM)\n"
            f"- **Stretch B** : {payload.get('stretch_rate_b', 1.0)}×\n"
            f"- **Transition** : {payload.get('transition_sec', '?')} s ({payload.get('bars', bars)} mesures)\n"
            f"- **Profil sélectionné** : {payload.get('selected_profile', 'n/a')}\n"
            f"- **Fichier produit** : `{out_file.name}` dans `musique/mixes/`"
        ), None
    except (requests.RequestException, OSError, ValueError) as exc:
        LOG.info("MixFlow hors ligne ou injoignable (%s), repli local.", exc)
        return None, str(exc)

_DOSSIERS_MUSIQUE = [
    _RACINE / "musique" / "a_mixer",
    _RACINE / "musique",
    Path.home() / "Music",
    Path.home() / "Downloads",
] + ([Path(r"E:\Downloads\38833FF26BA1D.UnigramPreview_g9c9v27vpyspw!App")] if Path(r"E:\Downloads\38833FF26BA1D.UnigramPreview_g9c9v27vpyspw!App").exists() else [])

def _trouver_fichier_musique(recherche: str):
    """Recherche un fichier audio par nom partiel ou chemin direct."""
    if not recherche:
        return None
    direct_path = Path(recherche)
    if direct_path.exists() and direct_path.is_file():
        return direct_path

    r = recherche.lower().strip()
    extensions = ("*.mp3", "*.wav", "*.flac", "*.m4a", "*.aac")
    for dossier in _DOSSIERS_MUSIQUE:
        if dossier.exists():
            for ext in extensions:
                for f in dossier.glob(ext):
                    if r in f.stem.lower() or r in f.name.lower():
                        return f
    return None

@outil(
    nom="enchainement_automix",
    description="Mixe deux morceaux avec un moteur DJ professionnel : "
                "'auto' (recommandé : délègue au moteur MixFlow AI avec Demucs Stems + Critic, repli local si hors ligne), "
                "'beatmatch' (MixFlow AI ou verrouillage BPM/kicks local), "
                "'routine_brake' (Quick-mix club avec Stutter roll + arrêt vinyle), "
                "'routine_backspin' (Quick-mix avec coup de platine arrière), ou "
                "'echo_drop' (écho dub sur fin de phrase et drop).",
    parametres={
        "type": "object",
        "properties": {
            "morceau_a": {
                "type": "string",
                "description": "Nom ou extrait du premier morceau (ex: 'Tiakola - Jet Lag')."
            },
            "morceau_b": {
                "type": "string",
                "description": "Nom ou extrait du second morceau (ex: 'Tiakola - Coeur De Pirate')."
            },
            "technique": {
                "type": "string",
                "enum": ["auto", "beatmatch", "echo_drop", "routine_brake", "routine_backspin"],
                "description": "Style de mix : 'auto' (MixFlow AI Stems/Critic, défaut), 'beatmatch', 'echo_drop', 'routine_brake' ou 'routine_backspin'."
            },
            "nb_mesures": {
                "type": "integer",
                "description": "Nombre de mesures pour la transition (2 à 32, défaut: 8)."
            }
        },
        "required": ["morceau_a", "morceau_b"]
    },
    mcp_expose=True,
    affichage="toujours"
)
def enchainement_automix(morceau_a: str, morceau_b: str, technique: str = "auto", nb_mesures: int = 8):
    f_a = _trouver_fichier_musique(morceau_a)
    f_b = _trouver_fichier_musique(morceau_b)

    if not f_a:
        return f"Impossible de trouver le morceau '{morceau_a}' dans ta bibliothèque."
    if not f_b:
        return f"Impossible de trouver le morceau '{morceau_b}' dans ta bibliothèque."

    dossier_sorties = _RACINE / "musique" / "mixes"
    dossier_sorties.mkdir(parents=True, exist_ok=True)

    repli_note = ""
    if technique in ("auto", "beatmatch"):
        reponse_mixflow, raison_repli = _tenter_mixflow_render(f_a, f_b, nb_mesures, dossier_sorties)
        if reponse_mixflow is not None:
            return reponse_mixflow
        repli_note = f"\n- **Note** : Repli local activé (MixFlow indisponible : {raison_repli})"

    piste_a = _ENGINE.charger_piste(str(f_a))
    piste_b = _ENGINE.charger_piste(str(f_b))

    if technique == "routine_brake":
        mix, sr, info = _DJ_ENGINE.creer_routine_club(piste_a, piste_b, cue_out_a_sec=34.8, cue_in_b_sec=28.5, style_fx="stutter_brake")
        tag = "routine_brake"
    elif technique == "routine_backspin":
        mix, sr, info = _DJ_ENGINE.creer_routine_club(piste_a, piste_b, cue_out_a_sec=34.8, cue_in_b_sec=28.5, style_fx="backspin")
        tag = "routine_backspin"
    elif technique == "echo_drop":
        mix, sr, info = _ENGINE.creer_enchainement_echo_drop(piste_a, piste_b)
        tag = "echo_drop"
    else:
        mix, sr, info = _ENGINE.creer_enchainement_beatmatch(piste_a, piste_b, nb_mesures=nb_mesures)
        tag = f"beatmatch_{nb_mesures}bars"

    nom_out = f"mix_{tag}_{piste_a['nom'][:12]}_to_{piste_b['nom'][:12]}.wav"
    out_file = dossier_sorties / nom_out

    pcm = (np.clip(mix, -1.0, 1.0) * 32767).astype(np.int16)
    with wave.open(str(out_file), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())

    duree_totale_min = (len(mix) / sr) / 60.0

    details = "\n".join([f"- **{k.replace('_', ' ').capitalize()}** : {v}" for k, v in info.items()])

    return (
        f"[DJ MIX] **Mix Professionnel ({info['technique']}) généré !**\n\n"
        f"- **Piste 1** : {piste_a['nom']} ({info.get('bpm_source_a', info.get('bpm_a', ''))} BPM)\n"
        f"- **Piste 2** : {piste_b['nom']} ({info.get('bpm_source_b', info.get('bpm_b', ''))} BPM)\n"
        f"{details}\n"
        f"- **Durée totale du set** : {duree_totale_min:.1f} minutes\n"
        f"- **Fichier produit** : `{out_file.name}` dans `musique/mixes/`"
        f"{repli_note}"
    )
