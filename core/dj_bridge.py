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


def _curer_setlist_sync(prompt: str, tracks: list[dict[str, Any]]) -> dict[str, Any]:
    provider = llm()
    if not provider.disponible():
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

    systeme = (
        "Tu es RIOT-DJ, le copilote musical de MixFlow.\n"
        "Tu reçois une consigne DJ et la liste des pistes disponibles avec leurs métadonnées MIR "
        "(itemId, title, artist, bpm, camelotKey, energy, vocalRatio, durationSec).\n"
        "RÈGLES STRICTES :\n"
        "1. Ne calcule JAMAIS de secondes de coupe ni de fréquences DSP : MixFlow les calcule lui-même.\n"
        "2. Utilise UNIQUEMENT les itemId fournis dans la liste.\n"
        "3. Réponds UNIQUEMENT par un objet JSON valide sans texte autour :\n"
        "{\n"
        '  "orderedItemIds": ["id1", "id2", ...],\n'
        '  "rationale": "Explication concise en français de l\'arc du set",\n'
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
        {"consigne": prompt, "tracks": catalogue_compact},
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
        if not prompt:
            return JSONResponse({"ok": False, "erreur": "Consigne prompt vide"}, status_code=422)
        if not isinstance(tracks, list) or len(tracks) < 2:
            return JSONResponse({"ok": False, "erreur": "Au moins 2 pistes requises"}, status_code=422)

        try:
            res = await run_in_threadpool(_curer_setlist_sync, prompt, tracks)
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
