"""Pont temps réel & Copilote DJ LLM entre RIOT Studio (:8790) et MixFlow.

Fournit :
- GET  /api/dj/status     : disponibilité LLM, gestes et nombre de clients DJ.
- POST /api/dj/curate     : curation & ordonnancement narratif de setlist via core.llm + mémoire FTS5.
- POST /api/dj/preference : mémorisation d'une préférence DJ dans riot_memory.db.
- WS   /ws/dj             : diffusion temps réel des gestes caméra et du ducking TTS.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from typing import Any

from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from core import auth, memoire
from core.config import reglage
from core.llm import llm

LOG = logging.getLogger("riot.dj_bridge")

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]", ""}

MIXFLOW_STRATEGIES = frozenset({
    "beatmatch_blend",
    "eq_transition",
    "filter_sweep",
    "echo_out",
    "reverb_tail",
    "loop_transition",
    "wash_out",
    "vinyl_brake",
    "stutter_drop",
    "tempo_bridge",
    "riser_drop",
    "rhythmic_gate",
    "half_time_drop",
    "backspin_cut",
    "sub_swap_sculpt",
    "echo_freeze_throw",
    "crossfade",
    "energy_lift",
    "energy_drop",
    "instant_cut",
    "intro_skip",
    "outro_shorten",
    "silence_removal",
    "no_transition",
})


class DjEventHub:
    """Hub WebSocket thread-safe pour diffuser gestes et ducking TTS vers MixFlow."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[tuple[WebSocket, asyncio.AbstractEventLoop]] = []

    def register(self, websocket: WebSocket, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._clients.append((websocket, loop))

    def unregister(self, websocket: WebSocket) -> None:
        with self._lock:
            self._clients = [(ws, lp) for ws, lp in self._clients if ws is not websocket]

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> int:
        message = {"type": event_type, **(payload or {})}
        with self._lock:
            targets = list(self._clients)
        sent = 0
        for ws, loop in targets:
            if loop.is_closed():
                self.unregister(ws)
                continue
            try:
                asyncio.run_coroutine_threadsafe(ws.send_json(message), loop)
                sent += 1
            except Exception:
                LOG.debug("dj_bridge: suppression client WS fermé")
                self.unregister(ws)
        return sent


_HUB = DjEventHub()


def publier_evenement_dj(event_type: str, payload: dict[str, Any] | None = None) -> int:
    """Diffuse un événement temps réel vers les clients MixFlow connectés."""
    return _HUB.publish(event_type, payload)


def clients_dj_connectes() -> int:
    return _HUB.client_count()


def _est_connexion_locale(headers: Any, client: Any) -> bool:
    if headers.get("x-forwarded-for") or headers.get("x-forwarded-host"):
        return False
    host = (headers.get("host", "") or "").split(":")[0].strip().lower()
    client_host = (getattr(client, "host", "") or "").strip().lower()
    user_agent = (headers.get("user-agent", "") or "").strip().lower()
    if client_host and client_host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return False
    if host == "testserver" and user_agent == "testclient":
        return True
    return host in _LOCAL_HOSTS


def _autorise_requete(request: Request) -> bool:
    if _est_connexion_locale(request.headers, request.client):
        return True
    token = (
        request.headers.get("x-jarvis-token")
        or request.cookies.get("keranos_token")
        or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    )
    return bool(token and auth.session_valide(token))


_CAMELOT_RE = re.compile(r"^(\d{1,2})([AB])$", re.IGNORECASE)

# Playbook DJ réel aligné sur les capacités DSP réelles de MixFlow (`decisionEngine.ts`).
_DJ_PLAYBOOK_GUIDE = (
    "PLAYBOOK DJ PRO (règles réelles de mix à respecter impérativement) :\n"
    "- Même tonalité / Camelot ±1 / relative A↔B ET |ΔBPM| ≤ 6 % : privilégie un blend harmonique long "
    "(`sub_swap_sculpt`, `beatmatch_blend`, `eq_transition`, `filter_sweep`).\n"
    "- Deux morceaux très chantés (vocalRatio > 0.42 chacun) : JAMAIS de superposition vocale brute — "
    "mets `forceSafe: true` et choisis `sub_swap_sculpt`, `loop_transition`, `outro_shorten` ou `echo_out`.\n"
    "- Écart BPM moyen (6 % < ΔBPM ≤ 14 %) : utilise `tempo_bridge` ou `loop_transition`.\n"
    "- Grand écart BPM (> 14 % même après repli demi/double temps) : INTERDICTION de beatmatch long — "
    "utilise une rupture propre type Open Format (`echo_out`, `echo_freeze_throw`, `vinyl_brake`, `backspin_cut`, `wash_out`, `instant_cut`).\n"
    "- Forte montée d'énergie (Δénergie ≥ +0.18) : `riser_drop`, `stutter_drop`, `rhythmic_gate`, `half_time_drop`.\n"
    "- Descente / retour au calme (Δénergie ≤ -0.18) : `reverb_tail`, `echo_out`, `wash_out`."
)


def _compatibilite_camelot(key_a: str | None, key_b: str | None) -> float | None:
    if not key_a or not key_b:
        return None
    m_a = _CAMELOT_RE.match(str(key_a).strip())
    m_b = _CAMELOT_RE.match(str(key_b).strip())
    if not m_a or not m_b:
        return None
    num_a, let_a = int(m_a.group(1)), m_a.group(2).upper()
    num_b, let_b = int(m_b.group(1)), m_b.group(2).upper()
    if not (1 <= num_a <= 12 and 1 <= num_b <= 12):
        return None
    raw_dist = abs(num_a - num_b)
    wheel_dist = min(raw_dist, 12 - raw_dist)
    if wheel_dist == 0 and let_a == let_b:
        return 1.0
    if wheel_dist == 0 and let_a != let_b:
        return 0.92
    if wheel_dist == 1 and let_a == let_b:
        return 0.88
    if wheel_dist == 1 and let_a != let_b:
        return 0.65
    if wheel_dist == 2 and let_a == let_b:
        return 0.58
    if wheel_dist == 7 and let_a == let_b:
        return 0.50
    return round(max(0.05, 1.0 - 0.18 * wheel_dist), 2)


def _ecart_bpm_octaves(bpm_a: float | None, bpm_b: float | None) -> float | None:
    try:
        a = float(bpm_a or 0)
        b = float(bpm_b or 0)
    except (TypeError, ValueError):
        return None
    if a <= 0 or b <= 0:
        return None
    candidats = [abs(b - mult * a) / (mult * a) for mult in (1.0, 2.0, 0.5)]
    return round(min(candidats), 4)


def analyser_transition_dj(track_a: dict[str, Any], track_b: dict[str, Any]) -> dict[str, Any]:
    """Diagnostic déterministe de DJ pro entre deux pistes basé sur BPM, Camelot, voix et énergie."""
    diff_ratio = _ecart_bpm_octaves(track_a.get("bpm"), track_b.get("bpm"))
    camelot_score = _compatibilite_camelot(track_a.get("camelotKey"), track_b.get("camelotKey"))

    voc_a = float(track_a.get("vocalRatio") or 0.0)
    voc_b = float(track_b.get("vocalRatio") or 0.0)
    vocal_clash = voc_a > 0.42 and voc_b > 0.42

    energy_a = track_a.get("energy")
    energy_b = track_b.get("energy")
    energy_delta = (
        round(float(energy_b) - float(energy_a), 3)
        if isinstance(energy_a, (int, float)) and isinstance(energy_b, (int, float))
        else 0.0
    )

    if diff_ratio is not None and diff_ratio > 0.14:
        recommended = ["echo_out", "echo_freeze_throw", "vinyl_brake", "backspin_cut", "wash_out", "instant_cut"]
        regime = "open_format_rupture"
        force_safe = vocal_clash
    elif diff_ratio is not None and diff_ratio > 0.06:
        recommended = ["tempo_bridge", "loop_transition", "echo_out"]
        regime = "tempo_bridge"
        force_safe = vocal_clash
    elif vocal_clash:
        recommended = ["sub_swap_sculpt", "loop_transition", "outro_shorten", "echo_out"]
        regime = "vocal_protection"
        force_safe = True
    elif camelot_score is not None and camelot_score < 0.5:
        recommended = ["echo_out", "filter_sweep", "vinyl_brake", "wash_out"]
        regime = "harmonic_caution"
        force_safe = True
    elif energy_delta >= 0.18:
        recommended = ["riser_drop", "stutter_drop", "rhythmic_gate", "sub_swap_sculpt"]
        regime = "energy_build"
        force_safe = False
    elif energy_delta <= -0.18:
        recommended = ["reverb_tail", "echo_out", "wash_out", "eq_transition"]
        regime = "energy_release"
        force_safe = False
    else:
        recommended = ["sub_swap_sculpt", "beatmatch_blend", "eq_transition", "filter_sweep"]
        regime = "harmonic_blend"
        force_safe = False

    return {
        "fromItemId": str(track_a.get("itemId") or ""),
        "toItemId": str(track_b.get("itemId") or ""),
        "regime": regime,
        "bpmDiffPct": round(diff_ratio * 100, 1) if diff_ratio is not None else None,
        "camelotScore": camelot_score,
        "vocalClash": vocal_clash,
        "energyDelta": energy_delta,
        "forceSafe": force_safe,
        "recommendedStrategies": recommended,
    }


def _extraire_json_objet(texte: str) -> dict[str, Any]:
    brut = (texte or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", brut, flags=re.IGNORECASE)
    if fence:
        brut = fence.group(1).strip()
    debut = brut.find("{")
    fin = brut.rfind("}")
    if debut == -1 or fin <= debut:
        raise ValueError("Réponse LLM sans objet JSON valide")
    data = json.loads(brut[debut : fin + 1])
    if not isinstance(data, dict):
        raise ValueError("Objet JSON attendu")
    return data


def _normaliser_curation(
    raw: dict[str, Any],
    tracks: list[dict[str, Any]],
) -> dict[str, Any]:
    valid_ids = [str(t["itemId"]) for t in tracks if t.get("itemId")]
    valid_set = set(valid_ids)

    ordered: list[str] = []
    seen: set[str] = set()
    for item_id in raw.get("orderedItemIds") or []:
        sid = str(item_id)
        if sid in valid_set and sid not in seen:
            ordered.append(sid)
            seen.add(sid)
    for sid in valid_ids:
        if sid not in seen:
            ordered.append(sid)
            seen.add(sid)

    directives: list[dict[str, Any]] = []
    for entry in raw.get("pairDirectives") or []:
        if not isinstance(entry, dict):
            continue
        from_id = str(entry.get("fromItemId") or "")
        to_id = str(entry.get("toItemId") or "")
        if from_id not in valid_set or to_id not in valid_set or from_id == to_id:
            continue
        strategy = entry.get("lockedStrategy")
        locked = str(strategy) if isinstance(strategy, str) and strategy in MIXFLOW_STRATEGIES else None
        directives.append({
            "fromItemId": from_id,
            "toItemId": to_id,
            "mood": str(entry.get("mood") or "auto")[:48],
            "forceSafe": bool(entry.get("forceSafe", False)),
            "lockedStrategy": locked,
            "note": str(entry.get("note") or "")[:180],
        })

    rationale = str(raw.get("rationale") or "Ordre optimisé selon ta consigne DJ.").strip()[:500]
    return {
        "orderedItemIds": ordered,
        "pairDirectives": directives,
        "rationale": rationale,
    }


def _curer_setlist_sync(
    prompt: str,
    tracks: list[dict[str, Any]],
    keep_order: bool = False,
) -> dict[str, Any]:
    valid_ids = [str(t["itemId"]) for t in tracks if t.get("itemId")]
    pair_diagnostics = [
        analyser_transition_dj(tracks[i], tracks[i + 1])
        for i in range(len(tracks) - 1)
    ]

    provider = llm()
    if not provider.disponible():
        if len(tracks) == 2 and pair_diagnostics:
            diag = pair_diagnostics[0]
            return {
                "orderedItemIds": valid_ids,
                "pairDirectives": [{
                    "fromItemId": diag["fromItemId"],
                    "toItemId": diag["toItemId"],
                    "mood": "club" if diag["energyDelta"] >= 0.15 else "smooth",
                    "forceSafe": bool(diag["forceSafe"]),
                    "lockedStrategy": diag["recommendedStrategies"][0],
                    "note": f"Playbook DJ ({diag['regime']})",
                }],
                "rationale": f"Transition calculée selon les règles DJ ({diag['regime']}).",
                "model": "RIOT-Playbook",
            }
        raise RuntimeError("Aucun provider LLM RIOT disponible actuellement")

    notes_memoire = []
    try:
        hits = memoire.rechercher_fts("dj mix automix transition bpm camelot", limite=5)
        notes_memoire = [f"- {h.get('cle')}: {h.get('valeur')}" for h in hits if h.get("valeur")]
    except Exception:
        notes_memoire = []

    memoire_bloc = (
        "\nPréférences DJ mémorisées :\n" + "\n".join(notes_memoire)
        if notes_memoire
        else ""
    )

    order_rule = (
        "2b. `keepOrder` est actif : conserve STRICTEMENT l'ordre exact des itemId reçus.\n"
        if keep_order
        else ""
    )

    systeme = (
        "Tu es RIOT-DJ, le copilote musical autonome de MixFlow.\n"
        "Tu reçois une consigne (ou une demande automatique pour non-DJ), la liste des pistes MIR "
        "et un pré-diagnostic DJ réel (`pairDiagnostics`).\n"
        f"{_DJ_PLAYBOOK_GUIDE}\n"
        "RÈGLES STRICTES :\n"
        "1. Ne calcule JAMAIS de secondes de coupe ni de fréquences DSP : MixFlow les calcule lui-même.\n"
        "2. Utilise UNIQUEMENT les itemId fournis dans la liste.\n"
        f"{order_rule}"
        "3. Pour chaque transition, privilégie une stratégie issue de `recommendedStrategies` du diagnostic DJ.\n"
        "4. Réponds UNIQUEMENT par un objet JSON valide sans texte autour :\n"
        "{\n"
        '  "orderedItemIds": ["id1", "id2", ...],\n'
        '  "rationale": "Explication concise et accessible en français (sans jargon excessif)",\n'
        '  "pairDirectives": [\n'
        '    {"fromItemId": "id1", "toItemId": "id2", "mood": "club|chill|impact|smooth", '
        '"forceSafe": false, "lockedStrategy": null, "note": "conseil court"}\n'
        "  ]\n"
        "}\n"
        f"Stratégies autorisées pour lockedStrategy (ou null) : {', '.join(sorted(MIXFLOW_STRATEGIES))}."
        f"{memoire_bloc}"
    )

    catalogue_compact = [
        {
            "itemId": t.get("itemId"),
            "title": t.get("title"),
            "artist": t.get("artist"),
            "bpm": t.get("bpm"),
            "camelotKey": t.get("camelotKey"),
            "energy": t.get("energy"),
            "vocalRatio": t.get("vocalRatio"),
            "durationSec": t.get("durationSec"),
        }
        for t in tracks[:80]
    ]
    user_msg = json.dumps(
        {
            "consigne": prompt,
            "keepOrder": keep_order,
            "tracks": catalogue_compact,
            "pairDiagnostics": pair_diagnostics[:25],
        },
        ensure_ascii=False,
    )
    rep = provider.repondre(systeme, [{"role": "user", "content": user_msg}], [])
    texte = "\n".join(
        getattr(b, "text", "")
        for b in getattr(rep, "content", []) or []
        if getattr(b, "type", "") == "text"
    )
    parsed = _extraire_json_objet(texte)
    result = _normaliser_curation(parsed, tracks)
    if keep_order:
        result["orderedItemIds"] = valid_ids
    result["model"] = getattr(provider, "nom", "RIOT")
    return result


def monter_routes(app) -> None:
    """Monte /api/dj/* et WS /ws/dj sur le serveur unifié FastAPI de RIOT."""

    @app.get("/api/dj/status")
    def api_dj_status(request: Request):
        if not _autorise_requete(request):
            return JSONResponse({"ok": False, "erreur": "Non autorisé"}, status_code=403)
        gestures_active = False
        try:
            from core import gestes
            gestures_active = bool(gestes.actif())
        except Exception:
            pass
        llm_ready = False
        try:
            llm_ready = bool(llm().disponible())
        except Exception:
            pass
        return {
            "ok": True,
            "llm_ready": llm_ready,
            "gestures_active": gestures_active,
            "connected_clients": _HUB.client_count(),
        }

    @app.post("/api/dj/curate")
    async def api_dj_curate(request: Request):
        if not _autorise_requete(request):
            return JSONResponse({"ok": False, "erreur": "Non autorisé"}, status_code=403)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "erreur": "JSON invalide"}, status_code=400)

        prompt = str((body or {}).get("prompt") or "").strip()
        tracks = (body or {}).get("tracks")
        keep_order = bool((body or {}).get("keepOrder", False))
        if not prompt:
            return JSONResponse({"ok": False, "erreur": "Consigne prompt vide"}, status_code=422)
        if not isinstance(tracks, list) or len(tracks) < 2:
            return JSONResponse({"ok": False, "erreur": "Au moins 2 pistes requises"}, status_code=422)

        try:
            res = await run_in_threadpool(_curer_setlist_sync, prompt, tracks, keep_order)
            return {"ok": True, **res}
        except RuntimeError as err:
            return JSONResponse({"ok": False, "erreur": str(err)}, status_code=503)
        except Exception as err:
            LOG.warning("dj_bridge: curation échouée (%s)", err)
            return JSONResponse({"ok": False, "erreur": f"Curation impossible : {err}"}, status_code=422)

    @app.post("/api/dj/preference")
    async def api_dj_preference(request: Request):
        if not _autorise_requete(request):
            return JSONResponse({"ok": False, "erreur": "Non autorisé"}, status_code=403)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "erreur": "JSON invalide"}, status_code=400)
        cle = str((body or {}).get("key") or "regle_dj").strip()[:80]
        valeur = str((body or {}).get("value") or "").strip()[:500]
        if not valeur:
            return JSONResponse({"ok": False, "erreur": "Préférence vide"}, status_code=422)
        memoire.memoriser_entite("preference_dj", cle, valeur)
        return {"ok": True, "key": cle}

    @app.websocket("/ws/dj")
    async def ws_dj(websocket: WebSocket):
        await websocket.accept()
        if not _est_connexion_locale(websocket.headers, websocket.client):
            token = websocket.query_params.get("token") or websocket.cookies.get("keranos_token")
            if not auth.session_valide(token):
                try:
                    msg = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
                    if isinstance(msg, dict) and msg.get("type") == "auth":
                        token = msg.get("token", "")
                except Exception:
                    token = ""
            if not auth.session_valide(token):
                await websocket.send_json({"type": "auth_error", "message": "Session requise"})
                await websocket.close(code=4001)
                return

        loop = asyncio.get_running_loop()
        _HUB.register(websocket, loop)
        await websocket.send_json({
            "type": "dj_ready",
            "connected_clients": _HUB.client_count(),
        })
        try:
            while True:
                data = await websocket.receive_json()
                if isinstance(data, dict) and data.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            _HUB.unregister(websocket)

    LOG.info("dj_bridge: routes montées (/api/dj/*, WS /ws/dj)")
