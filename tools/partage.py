"""Outils RIOT pour partager et recevoir des fichiers entre PC sur reseau local sans Internet."""
from pathlib import Path
from typing import Optional

from core import partage
from core.cli import _SESSION_CTX
from core.registre import outil


def _base_dir() -> Optional[Path]:
    p = _SESSION_CTX.get("projet_actif")
    return p if isinstance(p, Path) else None


@outil(
    nom="partager_fichier",
    description="Partage un fichier ou un dossier sur le reseau local (PC a PC, sans Internet et sans QR code). "
                "Demarre le serveur LAN local et retourne l'URL directe + la commande `riot /receive` a lancer sur l'autre PC.",
    parametres={
        "type": "object",
        "properties": {
            "chemin": {
                "type": "string",
                "description": "Chemin du fichier ou du dossier a partager (les dossiers sont automatiquement zippes).",
            },
            "duree_minutes": {
                "type": "integer",
                "default": 15,
                "description": "Duree de validite du lien en minutes (defaut: 15).",
            },
        },
        "required": ["chemin"],
    },
)
def partager_fichier(chemin: str, duree_minutes: int = 15) -> str:
    partage.demarrer_serveur_partage()
    try:
        res = partage.creer_partage(chemin, duree_min=duree_minutes, base_dir=_base_dir())
    except Exception as e:
        return f"[ERREUR] Impossible de partager '{chemin}' : {e}"
    lignes = [
        f"✓ Partage LAN prêt : {res['nom']} ({res['taille_octets']} octets, expire dans {res['expire_dans_min']} min)",
        f"ID partage : {res['id']}",
        f"URL principale : {res['url_principale']}",
        f"Commande PC récepteur (RIOT) : {res['commande_riot']}",
        f"Commande alternative (curl)  : {res['commande_curl']}",
    ]
    if len(res["urls"]) > 1:
        lignes.append("Autres IPs LAN détectées :")
        lignes.extend(f"  - {u}" for u in res["urls"][1:4])
    return "\n".join(lignes)


@outil(
    nom="ouvrir_reception_lan",
    description="Ouvre une boite de reception LAN temporaire sur ce PC pour recevoir des fichiers pousses par un autre PC sans Internet.",
    parametres={
        "type": "object",
        "properties": {
            "dossier": {
                "type": "string",
                "default": "",
                "description": "Dossier de destination (defaut: ~/Downloads/RIOT_Partages).",
            },
            "duree_minutes": {
                "type": "integer",
                "default": 15,
                "description": "Duree d'ouverture en minutes (defaut: 15).",
            },
        },
    },
)
def ouvrir_reception_lan(dossier: str = "", duree_minutes: int = 15) -> str:
    partage.demarrer_serveur_partage()
    try:
        res = partage.creer_inbox(dossier_dest=dossier or None, duree_min=duree_minutes, base_dir=_base_dir())
    except Exception as e:
        return f"[ERREUR] Impossible d'ouvrir la réception LAN : {e}"
    return "\n".join([
        f"✓ Réception LAN ouverte (ID: {res['id']}, dossier: {res['dossier']}, expire dans {res['expire_dans_min']} min)",
        f"URL réception : {res['url_principale']}",
        f"Commande sur l'autre PC (RIOT) : {res['commande_riot']}",
        f"Commande alternative (curl)     : {res['commande_curl']}",
    ])


@outil(
    nom="recevoir_fichier",
    description="Telecharge un fichier partage par un autre PC RIOT depuis son URL LAN (/api/share/...) sans Internet.",
    parametres={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL complete fournie par l'autre PC (/api/share/...)."},
            "destination": {"type": "string", "default": "", "description": "Dossier ou chemin local de sortie (optionnel)."},
        },
        "required": ["url"],
    },
)
def recevoir_fichier(url: str, destination: str = "") -> str:
    try:
        res = partage.telecharger_partage(url, destination=destination or None, base_dir=_base_dir())
        return f"✓ Fichier reçu : {res['fichier']} ({res['taille_octets']} octets en {res['duree_s']}s)"
    except Exception as e:
        return f"[ERREUR] Réception échouée : {e}"


@outil(
    nom="envoyer_fichier_lan",
    description="Envoie un fichier ou dossier local vers la boite de reception LAN (/api/share/inbox/...) d'un autre PC RIOT.",
    parametres={
        "type": "object",
        "properties": {
            "chemin": {"type": "string", "description": "Chemin du fichier ou dossier local a envoyer."},
            "url_reception": {"type": "string", "description": "URL de reception LAN de l'autre PC."},
        },
        "required": ["chemin", "url_reception"],
    },
)
def envoyer_fichier_lan(chemin: str, url_reception: str) -> str:
    try:
        res = partage.envoyer_vers_inbox(chemin, url_reception, base_dir=_base_dir())
        return f"✓ Envoyé : {res['fichier_envoye']} ({res['taille_octets']} octets en {res['duree_s']}s)"
    except Exception as e:
        return f"[ERREUR] Envoi échoué : {e}"


@outil(
    nom="arreter_partage_lan",
    description="Revoque un partage LAN actif par son ID (ou tous si vide) et supprime les archives temporaires.",
    parametres={
        "type": "object",
        "properties": {
            "identifiant": {"type": "string", "default": "", "description": "ID du partage/inbox a fermer (vide = tous)."},
        },
    },
)
def arreter_partage_lan(identifiant: str = "") -> str:
    nb = partage.revoquer_partage(identifiant)
    return f"✓ {nb} partage(s) LAN fermé(s)."
