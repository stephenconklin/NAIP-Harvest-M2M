"""
lib/m2m.py
==========
USGS Machine-to-Machine (M2M) API client for the NAIP Data Pipeline.

Handles all communication with the M2M REST API:
  - Token-based authentication (login-token endpoint)
  - NAIP scene search with spatial and temporal filters
  - Download option retrieval (filter to GeoTIFF products)
  - Download URL request and retrieval (staging poll loop)
  - Clean logout

M2M API reference: https://m2m.cr.usgs.gov/api/docs/json/
Authentication:    https://www.usgs.gov/media/files/m2m-application-token-documentation

All public methods raise M2MError on API-level failures so callers can
handle them uniformly without inspecting raw response payloads.
"""

import time
from typing import Any

import requests

from lib.logger import get_logger

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

M2M_BASE_URL = "https://m2m.cr.usgs.gov/api/api/json/stable"

# USGS EarthExplorer dataset alias for NAIP
NAIP_DATASET_NAME = "NAIP"

# Seconds to wait between polling download-retrieve for staged URLs.
# DDS can take 10–30 minutes to stage large NAIP files.
_POLL_INTERVAL = 30

# Maximum number of polling attempts before giving up on staging.
# 60 attempts × 30s = 30 minutes total wait.
_MAX_POLL_ATTEMPTS = 60


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class M2MError(Exception):
    """Raised when the M2M API returns an error response."""


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class M2MClient:
    """
    Thin wrapper around the USGS M2M REST API.

    Usage::

        with M2MClient(token="...") as client:
            scenes = client.search_naip(spatial_filter, date_ranges, max_results=1000)
            urls   = client.get_download_urls(scenes)
    """

    def __init__(self, username: str, token: str) -> None:
        """
        Args:
            username: Your USGS ERS username.
            token:    64-character M2M application token from your EROS profile.
        """
        self._username = username
        self._token = token
        self._api_key: str | None = None
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})

    # ------------------------------------------------------------------
    # Context manager — guarantees logout even on exception
    # ------------------------------------------------------------------

    def __enter__(self):
        self._login()
        return self

    def __exit__(self, *_):
        self._logout()

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def _login(self) -> None:
        """Authenticate with the M2M login-token endpoint."""
        log.info("Authenticating with USGS M2M API...")
        response = self._post("login-token", {"username": self._username, "token": self._token})
        self._api_key = response
        self._session.headers["X-Auth-Token"] = self._api_key
        log.info("M2M authentication successful.")

    def _logout(self) -> None:
        """Invalidate the current API key."""
        if self._api_key:
            try:
                self._post("logout", None)
                log.info("M2M session closed.")
            except M2MError:
                log.warning("M2M logout failed (session may already have expired).")
            finally:
                self._api_key = None

    # ------------------------------------------------------------------
    # Scene Search
    # ------------------------------------------------------------------

    def search_naip(
        self,
        spatial_filter: dict,
        date_ranges: list[dict],
        max_results: int = 50000,
    ) -> list[dict]:
        """
        Search the NAIP dataset for scenes matching spatial and temporal criteria.

        Args:
            spatial_filter: M2M spatialFilter dict (mbr format from aoi.py).
            date_ranges:    List of dicts with "start" and "end" keys (YYYY-MM-DD).
            max_results:    Maximum number of scenes to retrieve per date range.

        Returns:
            Flat list of M2M scene result dicts across all date ranges.
        """
        all_scenes: list[dict] = []

        for dr in date_ranges:
            start = dr["start"]
            end = dr["end"]
            log.info("Searching NAIP scenes: %s → %s", start, end)

            scenes = self._search_page(spatial_filter, start, end, max_results)
            log.info("  Found %d scene(s) for %s → %s", len(scenes), start, end)
            all_scenes.extend(scenes)

        # Deduplicate by entityId in case date ranges overlap
        seen: set[str] = set()
        unique: list[dict] = []
        for s in all_scenes:
            eid = s.get("entityId")
            if eid and eid not in seen:
                seen.add(eid)
                unique.append(s)

        log.info("Total unique scenes found: %d", len(unique))
        return unique

    def _search_page(
        self,
        spatial_filter: dict,
        start_date: str,
        end_date: str,
        max_results: int,
    ) -> list[dict]:
        """Single paginated M2M scene-search call."""
        payload = {
            "datasetName": NAIP_DATASET_NAME,
            "maxResults": min(max_results, 50000),
            "startingNumber": 1,
            "sceneFilter": {
                "spatialFilter": spatial_filter,
                "acquisitionFilter": {
                    "start": start_date,
                    "end":   end_date,
                },
            },
        }

        result = self._post("scene-search", payload)
        return result.get("results", [])

    # ------------------------------------------------------------------
    # Download Options
    # ------------------------------------------------------------------

    def get_download_options(self, scenes: list[dict]) -> list[dict]:
        """
        Retrieve available download products for a list of scenes.

        Filters to GeoTIFF products only. Each element of the returned list
        includes entityId, productId, and filesize (bytes, may be 0 if unknown).

        Args:
            scenes: Scene result dicts from search_naip().

        Returns:
            List of download option dicts ready for download-request.
        """
        entity_ids = [s["entityId"] for s in scenes]
        display_id_map = {s["entityId"]: s.get("displayId", "") for s in scenes}
        log.info("Fetching download options for %d scene(s)...", len(entity_ids))

        # M2M accepts up to 50,000 entityIds per call
        options: list[dict] = []
        for chunk in _chunks(entity_ids, 5000):
            payload = {
                "datasetName": NAIP_DATASET_NAME,
                "entityIds": chunk,
            }
            result = self._post("download-options", payload)
            options.extend(result)

        # Log all unique product names at DEBUG level for discovery.
        # On first run with a real token, check your log file to see exactly
        # what productName strings USGS returns for NAIP — then we can tighten
        # the filter below if needed.
        if log.isEnabledFor(10):  # DEBUG = 10
            seen_names: set[str] = set()
            for o in options:
                key = (o.get("productName", ""), o.get("downloadSystem", ""), o.get("available", ""))
                if key not in seen_names:
                    seen_names.add(key)
                    log.debug(
                        "  product: name=%r  system=%r  available=%r  filesize=%s",
                        o.get("productName"),
                        o.get("downloadSystem"),
                        o.get("available"),
                        o.get("filesize"),
                    )

        # Filter to available DDS products.
        # - available is a boolean True/False (confirmed from live API response).
        # - downloadSystem "dds" is the USGS Distributed Data System used for
        #   all NAIP tile products. NAIP exposes two products per scene:
        #     "Full Resolution" — uncompressed GeoTIFF (~450 MB)
        #     "Compressed"      — JPEG 2000 (~76 MB)
        #   _prefer_geotiff() selects "Full Resolution" when both are present.
        available = [
            o for o in options
            if o.get("available") is True and o.get("downloadSystem") == "dds"
        ]

        # Prefer GeoTIFF over JP2 where both options exist for the same scene.
        # Group by entityId, pick the best match per scene.
        tiff_options = _prefer_geotiff(available)

        for opt in tiff_options:
            eid = opt.get("entityId", "")
            if eid in display_id_map:
                opt["displayId"] = display_id_map[eid]

        log.info(
            "Download options: %d total, %d available via DDS, %d selected",
            len(options),
            len(available),
            len(tiff_options),
        )
        return tiff_options

    # ------------------------------------------------------------------
    # Download Request + Retrieval
    # ------------------------------------------------------------------

    def get_download_urls(self, download_options: list[dict]) -> list[dict]:
        """
        Request and retrieve download URLs for a list of download options.

        M2M stages downloads asynchronously. This method polls until all
        requested URLs are available or the poll limit is reached.

        Args:
            download_options: List of dicts from get_download_options().

        Returns:
            List of dicts, each with:
              - "url":      Direct download URL
              - "entityId": Scene entity ID
              - "filesize": Reported file size in bytes (may be 0)
              - "displayId": Human-readable scene name

        Raises:
            M2MError: If staging times out or the API reports an error.
        """
        if not download_options:
            return []

        # Build download request payload
        downloads = [
            {"entityId": o["entityId"], "productId": o["id"]}
            for o in download_options
        ]

        label = f"naip_pipeline_{int(time.time())}"
        log.info("Requesting %d download URL(s) from M2M...", len(downloads))

        request_payload = {
            "downloads": downloads,
            "label": label,
            "returnAvailable": True,
        }
        request_result = self._post("download-request", request_payload)
        log.debug("  download-request raw response: %s", request_result)

        display_id_map = {o["entityId"]: o.get("displayId", "") for o in download_options}

        available = request_result.get("availableDownloads", [])
        preparing = request_result.get("preparingDownloads", [])

        # preparingDownloads items carry entityId but not displayId — inject it.
        for item in preparing:
            eid = item.get("entityId", "")
            if eid in display_id_map and display_id_map[eid]:
                item["displayId"] = display_id_map[eid]

        # When M2M marks downloads as duplicates, they are already queued in DDS
        # under the original label. The staging URLs in preparingDownloads are
        # DDS ticket references — not downloadable. Final URLs come from
        # download-retrieve once DDS finishes staging.
        # duplicateProducts is documented as a map, but the API's PHP backend
        # serialises an empty map as [] rather than {} — guard against that.
        duplicate_products = request_result.get("duplicateProducts") or {}
        duplicate_labels = set(duplicate_products.values()) if isinstance(duplicate_products, dict) else set()

        log.info(
            "  Immediately available: %d | Staging (DDS queue): %d",
            len(available),
            len(preparing),
        )

        if preparing:
            # Use the original label if these are duplicate requests, because DDS
            # tracks them under the label from the first download-request call.
            poll_label = next(iter(duplicate_labels)) if duplicate_labels else label
            if duplicate_labels:
                log.debug(
                    "  Duplicate products queued under existing label '%s' — polling that label",
                    poll_label,
                )
            staged = self._poll_downloads(poll_label, len(preparing))
            available.extend(staged)

        # Normalise output shape
        result = []
        for dl in available:
            result.append({
                "url":       dl.get("url", ""),
                "entityId":  dl.get("entityId", ""),
                "filesize":  dl.get("filesize", 0),
                "displayId": dl.get("displayId", dl.get("entityId", "")),
            })

        log.info("Total download URLs retrieved: %d", len(result))
        return result

    def _poll_downloads(self, label: str, expected_count: int) -> list[dict]:
        """
        Poll download-retrieve until all staged downloads are available.

        Args:
            label:          The label used in the download-request call.
            expected_count: Number of staged downloads expected.

        Returns:
            List of available download dicts.
        """
        log.info(
            "Polling for %d staged download(s) (checking every %ds)...",
            expected_count,
            _POLL_INTERVAL,
        )
        collected: list[dict] = []

        for attempt in range(1, _MAX_POLL_ATTEMPTS + 1):
            time.sleep(_POLL_INTERVAL)

            retrieve_result = self._post("download-retrieve", {"label": label})
            available = retrieve_result.get("available", [])
            collected = available  # M2M returns cumulative list

            queue_size = retrieve_result.get("queueSize", "?")
            requested_count = len(retrieve_result.get("requested", []))

            log.info(
                "  Poll %d/%d: %d ready | %s queued | %d staging",
                attempt,
                _MAX_POLL_ATTEMPTS,
                len(collected),
                queue_size,
                requested_count,
            )

            if len(collected) >= expected_count:
                log.info("All staged downloads are ready.")
                break
        else:
            log.warning(
                "Staging timed out after %d attempts. Got %d of %d URL(s).",
                _MAX_POLL_ATTEMPTS,
                len(collected),
                expected_count,
            )

        return collected

    # ------------------------------------------------------------------
    # HTTP helper
    # ------------------------------------------------------------------

    def _post(self, endpoint: str, payload: Any) -> Any:
        """
        POST to an M2M endpoint and return the parsed data payload.

        Args:
            endpoint: M2M endpoint name (e.g. "scene-search").
            payload:  JSON-serialisable dict, or None.

        Returns:
            The "data" field from the M2M response.

        Raises:
            M2MError: On HTTP errors or M2M error codes.
        """
        url = f"{M2M_BASE_URL}/{endpoint}"
        try:
            resp = self._session.post(url, json=payload, timeout=60)
            resp.raise_for_status()
        except requests.exceptions.RequestException as exc:
            raise M2MError(f"HTTP error calling '{endpoint}': {exc}") from exc

        body = resp.json()
        error_code = body.get("errorCode")
        if error_code:
            raise M2MError(
                f"M2M API error on '{endpoint}': "
                f"[{error_code}] {body.get('errorMessage', 'no message')}"
            )

        return body.get("data")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _prefer_geotiff(options: list[dict]) -> list[dict]:
    """
    From a list of available DDS options, select one product per scene.

    Preference order (by productName, case-insensitive):
      1. Anything containing "full resolution"
      2. Anything containing "geotiff" or "tif"
      3. First available option (fallback — keeps us from silently dropping scenes)

    Groups by entityId so each scene contributes at most one download.
    """
    from collections import defaultdict
    by_entity: dict[str, list[dict]] = defaultdict(list)
    for o in options:
        by_entity[o.get("entityId", "")].append(o)

    selected: list[dict] = []
    for eid, opts in by_entity.items():
        chosen = None
        # Priority 1: "Full Resolution" — confirmed NAIP GeoTIFF product name
        for o in opts:
            name = (o.get("productName") or "").lower()
            if "full resolution" in name:
                chosen = o
                break
        # Priority 2: anything containing "geotiff" or "tif" (future-proofing)
        if chosen is None:
            for o in opts:
                name = (o.get("productName") or "").lower()
                if "geotiff" in name or "tif" in name:
                    chosen = o
                    break
        # Fallback: take first available DDS product rather than dropping the scene
        if chosen is None:
            chosen = opts[0]
        selected.append(chosen)

    return selected


def _chunks(lst: list, size: int):
    """Yield successive chunks of `size` from `lst`."""
    for i in range(0, len(lst), size):
        yield lst[i : i + size]
