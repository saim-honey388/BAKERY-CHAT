#!/usr/bin/env python3
"""
Minimal geocoding utilities (no policy logic):
- forward geocoding (address -> candidates)
- reverse geocoding (lat/lon -> address)
- distance calculation between branch and destination

Notes:
- Branch coordinates are derived by geocoding branch addresses from locations.json
- No fee/radius decisions here; only pure utilities
"""

import os
import json
import time
import math
from typing import Dict, Any, List, Optional, Tuple

import requests

# Resolve locations.json path (supports env override). Default is backend/data/raw/locations.json
_DEFAULT_LOCATIONS_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', 'data', 'raw', 'locations.json')
)
LOCATIONS_PATH = os.getenv('LOCATIONS_PATH', _DEFAULT_LOCATIONS_PATH)


class GeoUtil:
    def __init__(self, contact_email: Optional[str] = None, rps: float = 1.0):
        self.contact_email = contact_email or os.getenv('CONTACT_EMAIL', 'support@example.com')
        self.rps = max(0.2, rps)
        self._last_ts = 0.0
        self._branch_cache: Dict[str, Tuple[float, float]] = {}
        self._locations_mtime: Optional[float] = None
        # Preferred response language for Nominatim (default English)
        self.accept_language = os.getenv('GEO_LANG', 'en')

    def _headers(self) -> Dict[str, str]:
        return {
            'User-Agent': f"BakeryChat/1.0 ({self.contact_email})",
            'Accept': 'application/json',
            'Accept-Language': self.accept_language,
        }

    def _throttle(self):
        min_interval = 1.0 / self.rps
        now = time.time()
        sleep_for = (self._last_ts + min_interval) - now
        if sleep_for > 0:
            time.sleep(sleep_for)
        self._last_ts = time.time()

    def geocode(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        if not query:
            return []
        self._throttle()
        url = 'https://nominatim.openstreetmap.org/search'
        params = {
            'q': query,
            'format': 'json',
            'addressdetails': 1,
            'limit': max(1, min(limit, 10)),
            'accept-language': self.accept_language,
        }
        r = requests.get(url, params=params, headers=self._headers(), timeout=30)
        r.raise_for_status()
        return r.json() if r.text else []

    def reverse(self, lat: float, lon: float) -> Dict[str, Any]:
        self._throttle()
        url = 'https://nominatim.openstreetmap.org/reverse'
        params = {
            'lat': str(lat),
            'lon': str(lon),
            'format': 'json',
            'addressdetails': 1,
            'accept-language': self.accept_language,
        }
        r = requests.get(url, params=params, headers=self._headers(), timeout=30)
        r.raise_for_status()
        return r.json() if r.text else {}

    @staticmethod
    def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        R = 6371.0
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlambda = math.radians(lon2 - lon1)
        a = math.sin(dphi/2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda/2)**2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return R * c

    def _load_locations(self) -> List[Dict[str, Any]]:
        path = os.path.abspath(LOCATIONS_PATH)
        try:
            print(f"[LOCATIONS] loading from {path}")
            try:
                import os as _os
                mtime = _os.path.getmtime(path)
                print(f"[LOCATIONS] file mtime={mtime}")
                # Auto-invalidate branch cache if file changed on disk
                if self._locations_mtime is None:
                    self._locations_mtime = mtime
                elif self._locations_mtime != mtime:
                    print("[BRANCH CACHE] locations.json changed on disk; clearing branch cache")
                    self._branch_cache.clear()
                    self._locations_mtime = mtime
            except Exception:
                pass
            with open(path, 'r') as f:
                data = json.load(f)
                # Debug: print what we loaded for quick verification
                try:
                    names = [f"{(d.get('name') or '').strip()} → {(d.get('address') or '').strip()}" for d in (data or [])]
                    print("[LOCATIONS] entries:\n  - " + "\n  - ".join(names))
                except Exception:
                    pass
                return data
        except Exception:
            return []

    def _branch_coords(self, branch_name: str) -> Optional[Tuple[float, float]]:
        key = (branch_name or '').strip().lower()
        # Debug: show cache hit/miss info
        if key in self._branch_cache:
            coords = self._branch_cache[key]
            print(f"[BRANCH CACHE] HIT name='{branch_name}' -> lat={coords[0]}, lon={coords[1]}")
            return coords
        else:
            print(f"[BRANCH CACHE] MISS name='{branch_name}'")
        locations = self._load_locations()
        # Debug: show source file used for locations
        try:
            src_path = os.path.join(DATA_DIR, 'locations.json')
            print(f"[LOCATIONS] using file: {src_path}")
        except Exception:
            pass
        # Prefer exact match; then fallback to startswith to be tolerant of short names
        b = next((x for x in locations if (x.get('name') or '').strip().lower() == key), None)
        if not b:
            b = next((x for x in locations if (x.get('name') or '').strip().lower().startswith(key)), None)
        if not b:
            print(f"[BRANCH GEOCODE] FAILED lookup by name: '{branch_name}' (no matching entry in locations.json)")
            return None
        # Geocode strictly using the branch address from locations.json (no hardcoded country)
        q = (b.get('address') or '').strip()
        if not q:
            print(f"[BRANCH GEOCODE] FAILED name='{b.get('name')}' because address is empty in locations.json")
            return None
        # Add a small extra delay to separate back-to-back user/branch geocodes (helpful for Nominatim rate limits)
        try:
            print(f"[BRANCH GEOCODE] name='{b.get('name')}' address='{q}'")
            time.sleep(2)
        except Exception:
            pass
        results = self.geocode(q, limit=1)
        if not results:
            print(f"[BRANCH GEOCODE] FAILED name='{b.get('name')}' address='{q}' (no results)")
            return None
        lat = float(results[0]['lat'])
        lon = float(results[0]['lon'])
        print(f"[BRANCH GEOCODE] name='{b.get('name')}' → lat={lat}, lon={lon}")
        self._branch_cache[key] = (lat, lon)
        return lat, lon

    def distance_from_branch(self, branch_name: str, dest_lat: float, dest_lon: float) -> Optional[Dict[str, Any]]:
        bcoords = self._branch_coords(branch_name)
        if not bcoords:
            print(f"[DISTANCE] FAILED: branch coords not found for '{branch_name}'")
            return None
        dist_km = self.haversine_km(bcoords[0], bcoords[1], dest_lat, dest_lon)
        try:
            print(f"[DISTANCE DEBUG] dest=({dest_lat},{dest_lon}) branch=({bcoords[0]},{bcoords[1]}) km={round(dist_km,3)}")
        except Exception:
            pass
        return {
            'branch_coords': {'lat': bcoords[0], 'lon': bcoords[1]},
            'distance_km': round(dist_km, 3)
        }

    def clear_cache(self) -> None:
        """Clear cached branch coordinates."""
        try:
            self._branch_cache.clear()
            print("[BRANCH CACHE] Cleared branch geocode cache")
        except Exception:
            self._branch_cache = {}
            print("[BRANCH CACHE] Reinitialized branch geocode cache")


