"""Spotify Web API client with Client Credentials and 2026-compliant PKCE OAuth."""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from .config import Settings
from .models import PlaylistSummary, Track

logger = logging.getLogger(__name__)

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
DEFAULT_OAUTH_SCOPES = "playlist-read-private playlist-read-collaborative user-library-read"

_PLAYLIST_URL_RE = re.compile(
    r"(?:spotify:playlist:|open\.spotify\.com/(?:intl-[a-z]{2}/)?playlist/)([A-Za-z0-9]{22})"
)
_TRACK_URL_RE = re.compile(
    r"(?:spotify:track:|open\.spotify\.com/(?:intl-[a-z]{2}/)?track/)([A-Za-z0-9]{22})"
)
_BARE_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")


def parse_playlist_id(playlist_ref: str) -> str:
    """Extract a 22-character Spotify playlist ID from a URL, URI, or bare ID."""
    cleaned = playlist_ref.strip()
    if not cleaned:
        raise ValueError("Playlist ID or URL cannot be empty.")

    match = _PLAYLIST_URL_RE.search(cleaned)
    if match:
        return match.group(1)

    if _BARE_ID_RE.match(cleaned):
        return cleaned

    raise ValueError(
        f"Invalid Spotify playlist ID or URL: '{playlist_ref}'. "
        "Provide a 22-character ID, spotify:playlist:<id>, or open.spotify.com/playlist/<id> URL."
    )


def parse_track_id(track_ref: str) -> str:
    """Extract a 22-character Spotify track ID from a URL, URI, or bare ID."""
    cleaned = track_ref.strip()
    if not cleaned:
        raise ValueError("Track ID or URL cannot be empty.")

    match = _TRACK_URL_RE.search(cleaned)
    if match:
        return match.group(1)

    if _BARE_ID_RE.match(cleaned):
        return cleaned

    raise ValueError(
        f"Invalid Spotify track ID or URL: '{track_ref}'. "
        "Provide a 22-character ID, spotify:track:<id>, or open.spotify.com/track/<id> URL."
    )


def parse_spotify_ref(ref: str) -> tuple[str, str]:
    """Identify a Spotify reference as ('track', id) or ('playlist', id)."""
    cleaned = ref.strip()
    if not cleaned:
        raise ValueError("Spotify URL, URI, or ID cannot be empty.")

    track_match = _TRACK_URL_RE.search(cleaned)
    if track_match:
        return "track", track_match.group(1)

    playlist_match = _PLAYLIST_URL_RE.search(cleaned)
    if playlist_match:
        return "playlist", playlist_match.group(1)

    if _BARE_ID_RE.match(cleaned):
        return "playlist", cleaned

    raise ValueError(
        f"Invalid Spotify URL, URI, or ID: '{ref}'. "
        "Provide a Spotify track/playlist URL, URI, or 22-character ID."
    )


def generate_pkce_pair() -> tuple[str, str]:
    """Generate a (code_verifier, code_challenge) pair for OAuth 2.0 PKCE (S256)."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_pkce_auth_url(
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    scopes: str = DEFAULT_OAUTH_SCOPES,
) -> str:
    """Build Spotify's Authorization Code + PKCE login URL."""
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": scopes,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
    }
    return f"{SPOTIFY_AUTH_URL}?{urlencode(params)}"


def exchange_pkce_code(
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    http_client: Optional[httpx.Client] = None,
) -> dict[str, Any]:
    """Exchange an authorization code + PKCE verifier for Spotify access/refresh tokens."""
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    if http_client is not None:
        resp = http_client.post(SPOTIFY_TOKEN_URL, data=payload, timeout=15.0)
        resp.raise_for_status()
        return resp.json()

    with httpx.Client(timeout=15.0) as client:
        resp = client.post(SPOTIFY_TOKEN_URL, data=payload)
        resp.raise_for_status()
        return resp.json()


def parse_spotify_track_object(raw_track: dict[str, Any], index: int = 1) -> Optional[Track]:
    """Convert a raw Spotify track object into a Track, skipping local/episode/empty items."""
    if not isinstance(raw_track, dict):
        logger.warning("Skipping entry #%d: missing or unavailable track metadata.", index)
        return None

    if raw_track.get("is_local"):
        logger.warning(
            "Skipping local-only Spotify track '%s' (cannot be resolved reliably).",
            raw_track.get("name", "unknown"),
        )
        return None

    item_type = raw_track.get("type")
    if item_type and item_type != "track":
        logger.warning(
            "Skipping non-music item '%s' (type=%s).", raw_track.get("name", "unknown"), item_type
        )
        return None

    title = (raw_track.get("name") or "").strip()
    if not title:
        logger.warning("Skipping entry #%d: empty track title.", index)
        return None

    raw_artists = raw_track.get("artists") or []
    artists = [
        a["name"].strip()
        for a in raw_artists
        if isinstance(a, dict) and a.get("name") and a["name"].strip()
    ]
    if not artists:
        artists = ["Unknown Artist"]

    album_obj = raw_track.get("album") or {}
    album_name = album_obj.get("name") or None
    release_date = album_obj.get("release_date") or ""
    release_year = release_date[:4] if len(release_date) >= 4 else None

    images = album_obj.get("images") or []
    cover_url = images[0].get("url") if images and isinstance(images[0], dict) else None

    return Track(
        title=title,
        artists=artists,
        spotify_id=raw_track.get("id") or None,
        album=album_name,
        duration_ms=raw_track.get("duration_ms"),
        track_number=raw_track.get("track_number") or index,
        release_year=release_year,
        cover_url=cover_url,
    )


def parse_spotify_track_item(item: dict[str, Any], index: int = 1) -> Optional[Track]:
    """Convert a Spotify playlist item dict into a Track, skipping unavailable/local/episode items."""
    if not isinstance(item, dict):
        return None

    # Support both legacy 'track' key and Feb 2026 '/items' 'item' key.
    raw_track = item.get("track") or item.get("item")
    if not isinstance(raw_track, dict):
        logger.warning("Skipping playlist entry #%d: missing or unavailable track metadata.", index)
        return None
    return parse_spotify_track_object(raw_track, index=index)


@dataclass
class SpotifyClient:
    """Lazy wrapper around Spotipy supporting both Client Credentials and User OAuth tokens."""

    settings: Settings
    access_token: Optional[str] = None
    _sp: Any = None

    def _get_sp(self) -> Any:
        if self._sp is not None:
            return self._sp

        import spotipy
        from spotipy.oauth2 import SpotifyClientCredentials

        if self.access_token:
            self._sp = spotipy.Spotify(auth=self.access_token)
            return self._sp

        if not self.settings.has_spotify_credentials:
            raise RuntimeError(
                "Spotify credentials are not configured. Set SPOTIFY_CLIENT_ID and "
                "SPOTIFY_CLIENT_SECRET in .env, or use CSV/JSON import."
            )

        auth_manager = SpotifyClientCredentials(
            client_id=self.settings.spotify_client_id,
            client_secret=self.settings.spotify_client_secret,
        )
        self._sp = spotipy.Spotify(auth_manager=auth_manager)
        return self._sp

    def get_track(self, track_ref: str) -> tuple[str, list[Track]]:
        """Fetch a single Spotify track by URL, URI, or ID."""
        track_id = parse_track_id(track_ref)
        sp = self._get_sp()
        raw = sp.track(track_id)
        parsed = parse_spotify_track_object(raw, index=1)
        if parsed is None:
            raise ValueError(f"Track '{track_ref}' could not be parsed or is unavailable.")
        return f"{parsed.primary_artist} - {parsed.title}", [parsed]

    def get_playlist_metadata(self, playlist_ref: str) -> PlaylistSummary:
        playlist_id = parse_playlist_id(playlist_ref)
        sp = self._get_sp()
        data = sp.playlist(
            playlist_id, fields="id,name,public,owner(display_name),images,tracks(total)"
        )
        images = data.get("images") or []
        return PlaylistSummary(
            id=data.get("id", playlist_id),
            name=data.get("name") or playlist_id,
            track_count=(data.get("tracks") or {}).get("total", 0),
            owner=(data.get("owner") or {}).get("display_name", ""),
            image_url=images[0].get("url") if images else None,
            public=data.get("public"),
        )

    def get_playlist_tracks(self, playlist_ref: str) -> tuple[str, list[Track]]:
        """Fetch playlist name and all valid music tracks across all pages."""
        playlist_id = parse_playlist_id(playlist_ref)
        sp = self._get_sp()

        meta = self.get_playlist_metadata(playlist_id)
        results = sp.playlist_items(playlist_id, limit=50)
        raw_items = list(results.get("items") or [])
        while results.get("next"):
            results = sp.next(results)
            raw_items.extend(results.get("items") or [])

        tracks: list[Track] = []
        for idx, item in enumerate(raw_items, start=1):
            parsed = parse_spotify_track_item(item, index=idx)
            if parsed is not None:
                tracks.append(parsed)

        return meta.name, tracks

    def get_current_user_playlists(self) -> list[PlaylistSummary]:
        """List playlists for the OAuth-authenticated user via GET /me/playlists."""
        if not self.access_token:
            raise RuntimeError("User OAuth access token is required to list personal playlists.")

        sp = self._get_sp()
        results = sp.current_user_playlists(limit=50)
        raw_items = list(results.get("items") or [])
        while results.get("next"):
            results = sp.next(results)
            raw_items.extend(results.get("items") or [])

        summaries: list[PlaylistSummary] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            images = item.get("images") or []
            summaries.append(
                PlaylistSummary(
                    id=item["id"],
                    name=item.get("name") or "Untitled Playlist",
                    track_count=(item.get("tracks") or {}).get("total", 0),
                    owner=(item.get("owner") or {}).get("display_name", ""),
                    image_url=images[0].get("url") if images else None,
                    public=item.get("public"),
                )
            )
        return summaries

    def get_liked_songs(self) -> tuple[str, list[Track]]:
        """Fetch the authenticated user's Liked Songs via GET /me/tracks."""
        if not self.access_token:
            raise RuntimeError("User OAuth access token is required to read Liked Songs.")

        sp = self._get_sp()
        results = sp.current_user_saved_tracks(limit=50)
        raw_items = list(results.get("items") or [])
        while results.get("next"):
            results = sp.next(results)
            raw_items.extend(results.get("items") or [])

        tracks: list[Track] = []
        for idx, item in enumerate(raw_items, start=1):
            parsed = parse_spotify_track_item(item, index=idx)
            if parsed is not None:
                tracks.append(parsed)
        return "Liked Songs", tracks
