"""Raw Printables GraphQL calls — the fragile part, quarantined.

Everything that knows the shape of Printables' undocumented API lives in this
module and nowhere else. It raises the typed errors from ``errors.py`` rather
than returning sentinels, so the distinction between "network down", "they
changed the schema", and "this model has no STL" survives long enough to be
reported. ``adapter.py`` turns those back into a safe return value.

Nothing outside ``bambu_cli.printables`` should import this module.
"""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

from bambu_cli.catalog import CatalogEntry, FileCatalog
from bambu_cli.constants import DEFAULT_NETWORK_TIMEOUT
from bambu_cli.logging_utils import logger
from bambu_cli.netsafety import build_safe_opener, platecli_user_agent, polite_open
from bambu_cli.printables.errors import (
    PrintablesContractChanged,
    PrintablesFileNotFound,
    PrintablesModelUnavailable,
    PrintablesUnavailable,
)
from bambu_cli.textsafe import display_safe

_API_URL = "https://api.printables.com/graphql/"

# A GraphQL metadata response is a few KB. Cap the read so a hostile or broken
# endpoint cannot stream unbounded data into memory before we even parse it —
# the file download path has size limits, this metadata path had none.
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024

_MODEL_PATH_RE = re.compile(r"/model/(\d+)")


def is_printables_model_url(value):
    """True if *value* is a printables.com model page URL."""
    try:
        parsed = urlparse(value)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    return host in ("printables.com", "www.printables.com") and bool(_MODEL_PATH_RE.search(parsed.path))


def model_id_from_url(value):
    """Extract the numeric model id from a Printables model URL, or None."""
    if not is_printables_model_url(value):
        return None
    match = _MODEL_PATH_RE.search(urlparse(value).path)
    return match.group(1) if match else None


def gql_headers():
    """Headers for API calls.

    platecli identifies itself honestly to Printables and does not forge
    browser-only headers (Origin/Referer). Verified against
    https://api.printables.com/graphql/ on 2026-07-25: both the file-info query
    and the GetDownloadLink mutation return HTTP 200 with data using an honest
    User-Agent and no Origin/Referer.
    """
    return {
        "User-Agent": platecli_user_agent(),
        "Accept": "*/*",
        "Content-Type": "application/json",
    }


def _post_graphql(payload, opener, headers):
    """POST a GraphQL document and return the decoded JSON body.

    Raises ``PrintablesUnavailable`` if the endpoint could not be reached, and
    ``PrintablesContractChanged`` if what came back is not a JSON object.
    """
    req = urllib.request.Request(_API_URL, data=json.dumps(payload).encode(), headers=headers)
    try:
        with polite_open(opener, req, timeout=DEFAULT_NETWORK_TIMEOUT) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        raise PrintablesUnavailable(f"Network error querying the Printables API: {exc}") from exc
    except urllib.error.URLError as exc:
        raise PrintablesUnavailable(f"Network error querying the Printables API: {exc}") from exc
    except Exception as exc:
        raise PrintablesUnavailable(f"Could not query the Printables API: {exc}") from exc

    try:
        result = json.loads(raw)
    except Exception as exc:
        raise PrintablesContractChanged(f"Printables API returned a body that is not JSON: {exc}") from exc

    if not isinstance(result, dict):
        raise PrintablesContractChanged(f"Printables API returned {type(result).__name__}, expected a JSON object.")
    return result


def _raise_for_graphql_errors(result, model_id):
    """Raise if *result* carries a GraphQL error envelope.

    The standard envelope is ``{"errors": [...], "data": null}`` — note "data"
    EXISTS with value None, so ``result.get("data", {})`` yields None rather
    than {}. Every read of "data" in this module coerces with ``or {}`` for
    exactly that reason.
    """
    errors = result.get("errors")
    if not errors:
        return
    first = errors[0] if isinstance(errors, list) and errors else None
    detail = ""
    if isinstance(first, dict) and first.get("message"):
        detail = f": {display_safe(first['message'])}"
    raise PrintablesModelUnavailable(f"Printables API returned an error for model #{model_id}{detail}")


def _entry_file_size(entry: dict[str, Any]) -> int:
    val = entry.get("fileSize")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0:
        return int(val)
    return 0


_STL_ENDPOINT_FORMATS = frozenset({"stl", "step", "stp", "obj", "3mf"})
_GCODE_ENDPOINT_FORMATS = frozenset({"3mf", "gcode"})
_FORMAT_PRIORITY = {
    "stl": 0,
    "step": 1,
    "stp": 1,
    "obj": 2,
    "3mf": 3,
    "gcode": 4,
}


def _file_format(name: str) -> str:
    base = str(name or "").strip().lower()
    if "." not in base:
        return ""
    return base.rpartition(".")[-1]


def _collect_supported_files(stls_raw, gcodes_raw) -> list[tuple[dict[str, Any], str, str]]:
    """Collect supported Printables file records as ``(entry, format, file_type)`` tuples."""
    collected: list[tuple[dict[str, Any], str, str]] = []
    for entry in stls_raw:
        if not isinstance(entry, dict):
            continue
        fmt = _file_format(entry.get("name", ""))
        if fmt in _STL_ENDPOINT_FORMATS:
            collected.append((entry, fmt, "stl"))
    for entry in gcodes_raw:
        if not isinstance(entry, dict):
            continue
        fmt = _file_format(entry.get("name", ""))
        if fmt in _GCODE_ENDPOINT_FORMATS:
            collected.append((entry, fmt, "gcode"))
    return collected


def _pick_default_record(records: list[tuple[dict[str, Any], str, str]]) -> tuple[dict[str, Any], str, str]:
    """Choose the default Printables file: highest-priority format bucket, then largest file."""
    best_priority = min(_FORMAT_PRIORITY.get(fmt, 99) for _entry, fmt, _ft in records)
    bucket = [rec for rec in records if _FORMAT_PRIORITY.get(rec[1], 99) == best_priority]
    return max(bucket, key=lambda rec: _entry_file_size(rec[0]))


def get_file_catalog(model_id, source_url, headers, opener) -> FileCatalog:
    """Query Printables GraphQL and return a :class:`FileCatalog` of all supported files."""
    result = _post_graphql(
        {
            "variables": {"id": model_id},
            "query": "query($id: ID!){print(id: $id){name stls{name fileSize id} gcodes{name fileSize id}}}",
        },
        opener,
        headers,
    )
    _raise_for_graphql_errors(result, model_id)

    data = result.get("data")
    if data is not None and not isinstance(data, dict):
        raise PrintablesContractChanged("Printables API returned an unexpected data payload.")
    model = (data or {}).get("print")
    if not isinstance(model, dict):
        raise PrintablesModelUnavailable(f"Model #{model_id} not found on Printables.")

    stls_raw = model.get("stls") or []
    gcodes_raw = model.get("gcodes") or []
    if not isinstance(stls_raw, list):
        stls_raw = []
    if not isinstance(gcodes_raw, list):
        gcodes_raw = []

    records = _collect_supported_files(stls_raw, gcodes_raw)
    if not records:
        raise PrintablesModelUnavailable(
            "No STL, STEP, or 3MF files found for this model (supported: STL, STEP, OBJ, 3MF, G-code)."
        )

    default_rec = _pick_default_record(records)
    entries: list[CatalogEntry] = []
    for idx, (entry, fmt, file_type) in enumerate(records, start=1):
        file_id = entry.get("id")
        file_name = entry.get("name")
        if not file_id or not file_name:
            raise PrintablesContractChanged(
                f"A Printables file record for model #{model_id} has no id or name — "
                f"the API's file records changed shape."
            )
        entries.append(
            CatalogEntry(
                index=idx,
                name=str(file_name),
                format=fmt,
                size_bytes=_entry_file_size(entry),
                is_default=(entry is default_rec[0] and file_type == default_rec[2]),
                file_id=str(file_id),
                file_type=file_type,
            )
        )

    model_name = model.get("name")
    title = str(model_name) if isinstance(model_name, str) and model_name.strip() else None
    return FileCatalog(
        source=source_url,
        source_kind="printables",
        entries=tuple(entries),
        title=title,
    )


def get_file_info(model_id, headers, opener, *, file_selector=None, source_url=None):
    """Resolve a model id to ``(file_id, file_type, file_name)``."""
    catalog = get_file_catalog(
        model_id,
        source_url or f"https://www.printables.com/model/{model_id}",
        headers,
        opener,
    )
    logger.info(f"   Model: {display_safe(catalog.title or '?')}")

    chosen: CatalogEntry | None
    if file_selector is not None:
        try:
            chosen = catalog.select(file_selector)
        except ValueError as exc:
            raise PrintablesFileNotFound(str(exc)) from exc
        logger.info(
            f"   → Using selected {chosen.format.upper()}: {display_safe(chosen.name)} ({chosen.size_bytes // 1024}KB)"
        )
    else:
        chosen = catalog.default_entry
        if chosen is None:  # pragma: no cover -- get_file_catalog raises on empty
            raise PrintablesModelUnavailable(
                "No STL, STEP, or 3MF files found for this model (supported: STL, STEP, OBJ, 3MF, G-code)."
            )
        same_bucket = [
            e for e in catalog.entries if _FORMAT_PRIORITY.get(e.format, 99) == _FORMAT_PRIORITY.get(chosen.format, 99)
        ]
        if len(same_bucket) > 1 and chosen.format != "3mf":
            logger.info(f"   Found {len(same_bucket)} {chosen.format.upper()} files:")
            for item in same_bucket:
                logger.info(f"      • {display_safe(item.name)} ({item.size_bytes // 1024}KB)")
        if chosen.format == "3mf":
            logger.warning(
                "   ⚠️  No STL/STEP/OBJ files — falling back to 3MF "
                "(unsliced 3MF projects can be sliced with custom settings; pre-sliced 3MFs print as-is)"
            )
        logger.info(f"   → Using {chosen.format.upper()}: {display_safe(chosen.name)} ({chosen.size_bytes // 1024}KB)")

    if not chosen.file_id or not chosen.file_type or not chosen.name:
        raise PrintablesContractChanged(
            f"The Printables file chosen for model #{model_id} has no id or name — "
            f"the API's file records changed shape."
        )
    return chosen.file_id, chosen.file_type, chosen.name


def get_download_link(file_id, model_id, file_type, file_name, headers, opener):
    """Exchange a file id for a time-limited direct download URL."""
    result = _post_graphql(
        {
            "operationName": "GetDownloadLink",
            "variables": {"id": file_id, "printId": model_id, "source": "model_detail", "fileType": file_type},
            "query": (
                "mutation GetDownloadLink($id: ID!, $printId: ID!, $source: DownloadSourceEnum!, "
                "$fileType: DownloadFileTypeEnum!) { getDownloadLink(id: $id, printId: $printId, "
                "source: $source, fileType: $fileType) { ok output { link } errors { field messages } } }"
            ),
        },
        opener,
        headers,
    )
    _raise_for_graphql_errors(result, model_id)

    # Guard against `{"errors": [...], "data": null}` as well as non-dict
    # `data` or explicit `{"data": {"getDownloadLink": null}}` envelopes.
    data = result.get("data")
    if data is not None and not isinstance(data, dict):
        raise PrintablesContractChanged("Printables API returned an unexpected data payload.")
    data_dict = data or {}
    if "getDownloadLink" in data_dict:
        link_payload = data_dict["getDownloadLink"]
        if not isinstance(link_payload, dict):
            raise PrintablesContractChanged("Printables returned an unexpected getDownloadLink payload.")
    else:
        link_payload = {}

    if link_payload.get("ok"):
        output = link_payload.get("output") or {}
        link = output.get("link") if isinstance(output, dict) else None
        if isinstance(link, str) and link:
            return link, file_name
        if link:
            raise PrintablesContractChanged("Printables returned a download link that is not a string.")
        raise PrintablesContractChanged("Printables reported success but returned no download link.")

    errs = link_payload.get("errors") or []
    message = "unknown error"
    if isinstance(errs, list) and errs and isinstance(errs[0], dict):
        messages = errs[0].get("messages") or []
        if isinstance(messages, list) and messages:
            message = str(messages[0])
    raise PrintablesModelUnavailable(f"Printables refused the download link: {display_safe(message)}")


def default_opener():
    """The SSRF-guarded opener used unless a caller injects its own."""
    return build_safe_opener()
