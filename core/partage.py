"""Partage de fichiers PC a PC sur reseau local (LAN / Wi-Fi / Hotspot) sans Internet.

Concu sans QR code : genere une URL directe + commande RIOT prete a copier-coller
entre deux PC sur le meme reseau local, avec transfert HTTP en streaming par blocs,
protection par jeton secret en temps constant, et contournement automatique des proxys.
"""
import hmac
import ipaddress
import logging
import os
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, unquote

import psutil

from core.config import reglage

LOG = logging.getLogger("riot.partage")

_CHUNK_SIZE = 65536
_MAX_INBOX_BYTES_DEFAUT = 2 * 1024 * 1024 * 1024  # 2 Go
_DOSSIERS_EXCLUS_ZIP = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "dist",
    "build",
    ".pytest_cache",
}
_MOTIFS_IFACE_VIRTUELLE = (
    "virtualbox",
    "vmware",
    "vethernet",
    "hyper-v",
    "loopback",
    "wsl",
    "docker",
    "tailscale",
    "zerotier",
    "hamachi",
    "tun",
    "tap",
    "bluetooth",
)

_LOCK = threading.Lock()
_SHARES: Dict[str, Dict[str, Any]] = {}
_INBOXES: Dict[str, Dict[str, Any]] = {}
_SHARE_SERVER_THREAD: Optional[threading.Thread] = None
_SHARE_PORT_ACTIF: Optional[int] = None


def _port_libre(port: int) -> bool:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("0.0.0.0", port))
        s.close()
        return True
    except OSError:
        return False


def _port_serveur() -> int:
    if _SHARE_PORT_ACTIF:
        return _SHARE_PORT_ACTIF
    return int(reglage("serveur.port", reglage("pont_iphone.port", reglage("appels.port_stream", 8790))))


def demarrer_serveur_partage() -> int:
    """Garantit qu'un serveur HTTP exposant /api/share/* ecoute dans ce process (sans conflit de port ni tunnel)."""
    global _SHARE_SERVER_THREAD, _SHARE_PORT_ACTIF
    with _LOCK:
        try:
            from core import serveur
            if getattr(serveur, "_SERVEUR", None) and serveur._SERVEUR.is_alive():
                _SHARE_PORT_ACTIF = int(serveur._port())
                return _SHARE_PORT_ACTIF
        except Exception:
            pass

        if _SHARE_SERVER_THREAD and _SHARE_SERVER_THREAD.is_alive() and _SHARE_PORT_ACTIF:
            return _SHARE_PORT_ACTIF

        base_port = int(reglage("serveur.port", reglage("pont_iphone.port", reglage("appels.port_stream", 8790))))
        port_cible = None
        for p in [base_port, *range(base_port + 1, base_port + 25)]:
            if _port_libre(p):
                port_cible = p
                break
        if port_cible is None:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("0.0.0.0", 0))
            port_cible = int(s.getsockname()[1])
            s.close()

        from fastapi import FastAPI
        import uvicorn

        mini_app = FastAPI(title="RIOT LAN Share")
        monter_routes(mini_app)
        cfg = uvicorn.Config(mini_app, host="0.0.0.0", port=port_cible, log_level="warning")
        srv = uvicorn.Server(cfg)
        th = threading.Thread(target=srv.run, daemon=True, name="riot-lan-share")
        th.start()
        _SHARE_SERVER_THREAD = th
        _SHARE_PORT_ACTIF = port_cible

    for _ in range(30):
        try:
            socket.create_connection(("127.0.0.1", port_cible), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    return port_cible


def _assainir_nom_fichier(nom: str, defaut: str = "fichier.bin") -> str:
    brut = os.path.basename(str(nom or "").replace("\\", "/")).strip()
    if not brut or brut in (".", ".."):
        return defaut
    propre = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", brut).strip(" .")
    return (propre[:180] or defaut)


def _chemin_libre(dossier: Path, nom_fichier: str) -> Path:
    nom_ok = _assainir_nom_fichier(nom_fichier)
    cible = dossier / nom_ok
    if not cible.exists():
        return cible
    p = Path(nom_ok)
    stem, suffix = p.stem or "fichier", p.suffix
    idx = 1
    while True:
        cand = dossier / f"{stem} ({idx}){suffix}"
        if not cand.exists():
            return cand
        idx += 1


def _ip_route_defaut_lan() -> Optional[str]:
    """Tente de trouver l'IP locale sans exiger d'acces Internet reel."""
    for cible in ("192.168.1.1", "10.0.0.1"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            s.connect((cible, 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except Exception:
            pass
    return None


def ips_lan() -> List[str]:
    """Liste les IPv4 privees actives sur les cartes reseau locales (100% hors-ligne)."""
    prioritaires: List[str] = []
    secondaires: List[str] = []

    ip_route = _ip_route_defaut_lan()
    if ip_route:
        prioritaires.append(ip_route)

    try:
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
        for iface, liste in addrs.items():
            st = stats.get(iface)
            if st is not None and not st.isup:
                continue
            low = iface.lower()
            est_virt = any(m in low for m in _MOTIFS_IFACE_VIRTUELLE)
            for a in liste:
                if a.family != socket.AF_INET:
                    continue
                ip = (a.address or "").strip()
                if not ip:
                    continue
                try:
                    obj = ipaddress.ip_address(ip)
                except ValueError:
                    continue
                if obj.is_loopback or obj.is_link_local:
                    continue
                if obj.is_private:
                    if est_virt:
                        if ip not in prioritaires and ip not in secondaires:
                            secondaires.append(ip)
                    else:
                        if ip not in prioritaires:
                            prioritaires.append(ip)
    except Exception as e:
        LOG.debug("Enumeration interfaces LAN ignoree: %s", e)

    toutes = prioritaires + [ip for ip in secondaires if ip not in prioritaires]
    return toutes or ["127.0.0.1"]


def _purger_expires_verrou() -> None:
    maintenant = time.time()
    for store in (_SHARES, _INBOXES):
        expires = [k for k, v in store.items() if float(v.get("expire_ts", 0)) <= maintenant]
        for k in expires:
            item = store.pop(k, None)
            _nettoyer_item(item)


def _nettoyer_item(item: Optional[Dict[str, Any]]) -> None:
    if not item:
        return
    tmp_dir = item.get("temp_dir")
    if tmp_dir:
        try:
            shutil.rmtree(str(tmp_dir), ignore_errors=True)
        except Exception:
            pass


def _resoudre_cible(cible: str, base_dir: Optional[Path] = None) -> Path:
    p_str = str(cible or "").strip().strip('"').strip("'")
    if not p_str:
        raise ValueError("Chemin fichier ou dossier requis.")
    p = Path(p_str)
    if not p.is_absolute():
        racine = base_dir if (base_dir and base_dir.exists()) else Path.cwd()
        p = racine / p
    return p.resolve()


def _compresser_dossier(dossier: Path) -> tuple[Path, Path]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="riot_share_"))
    zip_path = tmp_dir / f"{_assainir_nom_fichier(dossier.name, 'dossier')}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(dossier):
            dirs[:] = [d for d in dirs if d not in _DOSSIERS_EXCLUS_ZIP]
            root_p = Path(root)
            for fn in files:
                fp = root_p / fn
                try:
                    rel = fp.relative_to(dossier)
                    zf.write(fp, arcname=str(rel))
                except Exception:
                    continue
    return zip_path, tmp_dir


def creer_partage(
    cible: str,
    duree_min: int = 15,
    max_telechargements: int = 0,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Expose un fichier (ou dossier zippe) en streaming HTTP sur le LAN avec jeton secret."""
    chemin = _resoudre_cible(cible, base_dir=base_dir)
    if not chemin.exists():
        raise FileNotFoundError(f"Introuvable : {chemin}")

    est_archive = False
    tmp_dir: Optional[Path] = None
    chemin_servi = chemin
    if chemin.is_dir():
        chemin_servi, tmp_dir = _compresser_dossier(chemin)
        est_archive = True

    taille = int(chemin_servi.stat().st_size)
    share_id = secrets.token_hex(4)
    secret = secrets.token_urlsafe(12)
    duree_sec = max(60, min(86400, int(duree_min or 15) * 60))
    expire_ts = time.time() + duree_sec
    port = _port_serveur()
    ips = ips_lan()
    urls = [f"http://{ip}:{port}/api/share/{share_id}?key={secret}" for ip in ips]

    entree = {
        "id": share_id,
        "secret": secret,
        "nom": chemin_servi.name,
        "source_nom": chemin.name,
        "chemin_servi": chemin_servi,
        "temp_dir": tmp_dir,
        "est_archive": est_archive,
        "taille": taille,
        "telechargements": 0,
        "max_telechargements": max(0, int(max_telechargements or 0)),
        "cree_ts": time.time(),
        "expire_ts": expire_ts,
        "evenements": [],
    }
    with _LOCK:
        _purger_expires_verrou()
        _SHARES[share_id] = entree

    return {
        "ok": True,
        "id": share_id,
        "nom": chemin_servi.name,
        "est_archive": est_archive,
        "taille_octets": taille,
        "expire_dans_min": round(duree_sec / 60),
        "port": port,
        "ips_lan": ips,
        "url_principale": urls[0],
        "urls": urls,
        "commande_riot": f'riot /receive "{urls[0]}"',
        "commande_curl": f'curl -L -o "{chemin_servi.name}" "{urls[0]}"',
    }


def creer_inbox(
    dossier_dest: Optional[str] = None,
    duree_min: int = 15,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Ouvre un point de reception LAN permettant a un autre PC d'envoyer un fichier."""
    if dossier_dest and str(dossier_dest).strip():
        dest = _resoudre_cible(str(dossier_dest), base_dir=base_dir)
    else:
        dest = (Path.home() / "Downloads" / "RIOT_Partages").resolve()
    dest.mkdir(parents=True, exist_ok=True)

    inbox_id = secrets.token_hex(4)
    secret = secrets.token_urlsafe(12)
    duree_sec = max(60, min(86400, int(duree_min or 15) * 60))
    expire_ts = time.time() + duree_sec
    port = _port_serveur()
    ips = ips_lan()
    urls = [f"http://{ip}:{port}/api/share/inbox/{inbox_id}?key={secret}" for ip in ips]

    entree = {
        "id": inbox_id,
        "secret": secret,
        "dossier": dest,
        "recus": [],
        "cree_ts": time.time(),
        "expire_ts": expire_ts,
        "evenements": [],
    }
    with _LOCK:
        _purger_expires_verrou()
        _INBOXES[inbox_id] = entree

    return {
        "ok": True,
        "id": inbox_id,
        "dossier": str(dest),
        "expire_dans_min": round(duree_sec / 60),
        "port": port,
        "ips_lan": ips,
        "url_principale": urls[0],
        "urls": urls,
        "commande_riot": f'riot /send "<chemin_fichier>" "{urls[0]}"',
        "commande_curl": f'curl -T "<chemin_fichier>" "{urls[0]}"',
    }


def lister_partages() -> Dict[str, Any]:
    maintenant = time.time()
    with _LOCK:
        _purger_expires_verrou()
        shares = [
            {
                "id": v["id"],
                "nom": v["nom"],
                "taille_octets": v["taille"],
                "telechargements": v["telechargements"],
                "est_archive": v["est_archive"],
                "reste_sec": max(0, int(v["expire_ts"] - maintenant)),
                "evenements": list(v["evenements"][-5:]),
            }
            for v in _SHARES.values()
        ]
        inboxes = [
            {
                "id": v["id"],
                "dossier": str(v["dossier"]),
                "recus": list(v["recus"]),
                "reste_sec": max(0, int(v["expire_ts"] - maintenant)),
                "evenements": list(v["evenements"][-5:]),
            }
            for v in _INBOXES.values()
        ]
    return {"shares": shares, "inboxes": inboxes}


def revoquer_partage(ident: str = "") -> int:
    cle = str(ident or "").strip()
    nb = 0
    with _LOCK:
        if not cle:
            nb = len(_SHARES) + len(_INBOXES)
            for item in list(_SHARES.values()):
                _nettoyer_item(item)
            _SHARES.clear()
            _INBOXES.clear()
            return nb
        if cle in _SHARES:
            _nettoyer_item(_SHARES.pop(cle))
            nb += 1
        if cle in _INBOXES:
            _INBOXES.pop(cle)
            nb += 1
    return nb


def _session_lan():
    import requests
    s = requests.Session()
    # Ignore HTTP_PROXY/HTTPS_PROXY pour joindre directement les IP LAN hors-ligne
    s.trust_env = False
    return s


def _nom_depuis_headers(headers: Any, url: str) -> str:
    cd = str(headers.get("content-disposition") or "")
    m_star = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", cd, re.IGNORECASE)
    if m_star:
        return _assainir_nom_fichier(unquote(m_star.group(1)))
    m_std = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.IGNORECASE)
    if m_std:
        return _assainir_nom_fichier(m_std.group(1))
    chemin_url = unquote(url.split("?")[0]).rstrip("/")
    return _assainir_nom_fichier(os.path.basename(chemin_url) or "fichier_recu.bin")


def telecharger_partage(
    url: str,
    destination: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Telecharge un fichier depuis une URL de partage LAN RIOT en streaming (hors-ligne)."""
    cible_url = str(url or "").strip().strip('"').strip("'")
    if not cible_url.startswith(("http://", "https://")):
        cible_url = f"http://{cible_url}"

    if destination and str(destination).strip():
        dest_p = _resoudre_cible(str(destination), base_dir=base_dir)
    else:
        dest_p = (Path.home() / "Downloads" / "RIOT_Partages").resolve()

    sess = _session_lan()
    t0 = time.perf_counter()
    with sess.get(cible_url, stream=True, timeout=(10, 120)) as r:
        if r.status_code != 200:
            detail = ""
            try:
                detail = r.json().get("detail", "")
            except Exception:
                detail = r.text[:200]
            raise RuntimeError(f"Echec transfert HTTP {r.status_code} : {detail or r.reason}")

        nom_distant = _nom_depuis_headers(r.headers, cible_url)
        if dest_p.exists() and dest_p.is_dir():
            fichier_final = _chemin_libre(dest_p, nom_distant)
        elif not dest_p.suffix or str(destination or "").strip().endswith(("/", "\\")):
            dest_p.mkdir(parents=True, exist_ok=True)
            fichier_final = _chemin_libre(dest_p, nom_distant)
        else:
            dest_p.parent.mkdir(parents=True, exist_ok=True)
            fichier_final = _chemin_libre(dest_p.parent, dest_p.name) if dest_p.exists() else dest_p

        tmp_part = fichier_final.with_name(f".{fichier_final.name}.{secrets.token_hex(4)}.part")
        total = 0
        try:
            with open(tmp_part, "wb") as fh:
                for chunk in r.iter_content(chunk_size=_CHUNK_SIZE):
                    if chunk:
                        fh.write(chunk)
                        total += len(chunk)
            os.replace(tmp_part, fichier_final)
        except Exception:
            try:
                tmp_part.unlink(missing_ok=True)
            except Exception:
                pass
            raise

    dt = round(time.perf_counter() - t0, 2)
    return {
        "ok": True,
        "fichier": str(fichier_final),
        "nom": fichier_final.name,
        "taille_octets": total,
        "duree_s": dt,
    }


def envoyer_vers_inbox(
    chemin_fichier: str,
    url_inbox: str,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Pousse un fichier local vers la boite de reception LAN d'un autre PC RIOT."""
    source = _resoudre_cible(chemin_fichier, base_dir=base_dir)
    if not source.exists():
        raise FileNotFoundError(f"Fichier introuvable : {source}")

    est_archive = False
    tmp_dir: Optional[Path] = None
    a_envoyer = source
    if source.is_dir():
        a_envoyer, tmp_dir = _compresser_dossier(source)
        est_archive = True

    cible_url = str(url_inbox or "").strip().strip('"').strip("'")
    if not cible_url.startswith(("http://", "https://")):
        cible_url = f"http://{cible_url}"

    taille = int(a_envoyer.stat().st_size)
    t0 = time.perf_counter()
    sess = _session_lan()
    try:
        headers = {
            "X-Riot-Filename": quote(a_envoyer.name, safe=""),
            "Content-Type": "application/octet-stream",
        }
        with open(a_envoyer, "rb") as fh:
            r = sess.put(cible_url, data=fh, headers=headers, timeout=(10, 300))
        if r.status_code != 200:
            raise RuntimeError(f"Refus reception HTTP {r.status_code} : {r.text[:220]}")
        rep = r.json()
    finally:
        if tmp_dir:
            shutil.rmtree(str(tmp_dir), ignore_errors=True)

    dt = round(time.perf_counter() - t0, 2)
    return {
        "ok": True,
        "fichier_envoye": a_envoyer.name,
        "est_archive": est_archive,
        "taille_octets": taille,
        "duree_s": dt,
        "reponse_distante": rep,
    }


def monter_routes(app) -> None:
    """Monte les endpoints FastAPI /api/share/* pour le partage LAN PC a PC."""
    from fastapi import HTTPException, Request
    from fastapi.responses import JSONResponse, StreamingResponse

    def _verifier_secret(entree: Dict[str, Any], request: Request) -> None:
        fourni = (
            request.query_params.get("key")
            or request.headers.get("x-riot-share-key")
            or ""
        ).strip()
        if not fourni or not hmac.compare_digest(fourni, entree["secret"]):
            raise HTTPException(status_code=403, detail="Cle de partage invalide ou manquante.")

    @app.get("/api/share/{share_id}")
    def route_telecharger_share(share_id: str, request: Request):
        with _LOCK:
            _purger_expires_verrou()
            entree = _SHARES.get(share_id)
            if not entree:
                raise HTTPException(status_code=404, detail="Partage introuvable ou expire.")
            _verifier_secret(entree, request)
            max_dl = int(entree.get("max_telechargements") or 0)
            if max_dl > 0 and entree["telechargements"] >= max_dl:
                raise HTTPException(status_code=410, detail="Limite de telechargements atteinte.")
            chemin: Path = entree["chemin_servi"]
            if not chemin.exists() or not chemin.is_file():
                raise HTTPException(status_code=404, detail="Fichier source indisponible.")
            entree["telechargements"] += 1
            nom_dl = entree["nom"]
            taille = int(chemin.stat().st_size)
            client_ip = request.client.host if request.client else "lan"
            entree["evenements"].append(f"Telechargement par {client_ip} ({nom_dl})")

        def _stream_file():
            with open(chemin, "rb") as fh:
                while True:
                    bloc = fh.read(_CHUNK_SIZE)
                    if not bloc:
                        break
                    yield bloc

        nom_ascii = re.sub(r'[^a-zA-Z0-9._ -]', '_', nom_dl) or "partage.bin"
        headers = {
            "Content-Disposition": f"attachment; filename=\"{nom_ascii}\"; filename*=UTF-8''{quote(nom_dl)}",
            "Content-Length": str(taille),
            "Cache-Control": "no-store",
        }
        return StreamingResponse(_stream_file(), media_type="application/octet-stream", headers=headers)

    async def _gerer_depot_inbox(inbox_id: str, request: Request):
        with _LOCK:
            _purger_expires_verrou()
            entree = _INBOXES.get(inbox_id)
            if not entree:
                raise HTTPException(status_code=404, detail="Boite de reception introuvable ou expiree.")
            _verifier_secret(entree, request)
            dossier: Path = entree["dossier"]

        nom_brut = (
            request.headers.get("x-riot-filename")
            or request.query_params.get("filename")
            or f"recu_{int(time.time())}.bin"
        )
        nom_sain = _assainir_nom_fichier(unquote(nom_brut), f"recu_{int(time.time())}.bin")
        dossier.mkdir(parents=True, exist_ok=True)
        cible = _chemin_libre(dossier, nom_sain)
        tmp_part = cible.with_name(f".{cible.name}.{secrets.token_hex(4)}.part")
        max_bytes = int(reglage("partage.max_octets", _MAX_INBOX_BYTES_DEFAUT) or _MAX_INBOX_BYTES_DEFAUT)
        total = 0
        try:
            with open(tmp_part, "wb") as fh:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise HTTPException(status_code=413, detail="Fichier trop volumineux pour la reception LAN.")
                    fh.write(chunk)
            os.replace(tmp_part, cible)
        except Exception:
            try:
                tmp_part.unlink(missing_ok=True)
            except Exception:
                pass
            raise

        client_ip = request.client.host if request.client else "lan"
        with _LOCK:
            if inbox_id in _INBOXES:
                _INBOXES[inbox_id]["recus"].append({"nom": cible.name, "chemin": str(cible), "taille": total})
                _INBOXES[inbox_id]["evenements"].append(f"Recu {cible.name} ({total} o) depuis {client_ip}")

        return JSONResponse({"ok": True, "nom": cible.name, "chemin": str(cible), "taille_octets": total})

    @app.put("/api/share/inbox/{inbox_id}")
    async def route_put_inbox(inbox_id: str, request: Request):
        return await _gerer_depot_inbox(inbox_id, request)

    @app.post("/api/share/inbox/{inbox_id}")
    async def route_post_inbox(inbox_id: str, request: Request):
        return await _gerer_depot_inbox(inbox_id, request)
