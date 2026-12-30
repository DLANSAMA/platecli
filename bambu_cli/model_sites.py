"""Model-sharing websites that platecli never fetches from.

Printables, MakerWorld, Thingiverse and similar sites want people, not
programs, to download files. platecli therefore never sends a request to them.
A link on one of these sites is handed back to the user: open the page in a
browser, download the file there, then give platecli the file.

Pure and offline (Rank 10): host matching and the hand-off error only. Opening
a browser is left to the interactive front-ends, which do it only when the
person asks.
"""

from __future__ import annotations

from typing import NamedTuple
from urllib.parse import urlparse

from bambu_cli.constants import EXIT_COMMAND_ERROR
from bambu_cli.errors import BambuError
from bambu_cli.jsonio import redact_url_credentials

CAUSE_MANUAL_DOWNLOAD = "manual_download_required"


class ModelSite(NamedTuple):
    """A site whose files the user downloads by hand."""

    domain: str
    name: str


MODEL_SITES: tuple[ModelSite, ...] = (
    ModelSite("printables.com", "Printables"),
    ModelSite("prusaprinters.org", "Printables"),  # its old address
    ModelSite("makerworld.com", "MakerWorld"),
    ModelSite("makerworld.com.cn", "MakerWorld"),
    ModelSite("thingiverse.com", "Thingiverse"),
    ModelSite("thangs.com", "Thangs"),
    ModelSite("cults3d.com", "Cults"),
    ModelSite("myminifactory.com", "MyMiniFactory"),
    ModelSite("crealitycloud.com", "Creality Cloud"),
)


def model_site_for_host(host: str | None) -> ModelSite | None:
    """The model site owning *host* (the domain or any subdomain), else None.

    Matches whole labels only, so ``printables.com.example.org`` and
    ``notprintables.com`` are not model sites.
    """
    name = (host or "").strip().lower().rstrip(".")
    if not name:
        return None
    for site in MODEL_SITES:
        if name == site.domain or name.endswith("." + site.domain):
            return site
    return None


def model_site_for_url(url: object) -> ModelSite | None:
    """The model site an http(s) URL points at, else None. Never raises, never touches the network."""
    if not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url.strip())
        scheme = parsed.scheme.lower()
        host = parsed.hostname
    except ValueError:
        return None
    if scheme not in ("http", "https"):
        return None
    return model_site_for_host(host)


def manual_download_message(site: ModelSite, command: str = "download") -> str:
    """The sentence set shown to a person, with the next step included."""
    return (
        f"platecli does not download from {site.name}. "
        f"Open the page in your browser, download the file there, "
        f"then run: {manual_download_next_step(command)}"
    )


def manual_download_next_step(command: str = "download") -> str:
    """The command to run once the file is on disk."""
    verb = command if command in ("job", "send") else "job"
    return f"plate {verb} <path of the downloaded file>"


def manual_download_error(url: str, command: str = "download") -> BambuError:
    """The hand-off error for a model-site link (exit 5, ``detail.cause``)."""
    site = model_site_for_url(url)
    if site is None:
        raise ValueError("not a model site URL")
    return BambuError(
        manual_download_message(site, command),
        exit_code=EXIT_COMMAND_ERROR,
        failed_step="validate",
        detail={
            "cause": CAUSE_MANUAL_DOWNLOAD,
            "site": site.name,
            "page_url": redact_url_credentials(url),
            "next_step": manual_download_next_step(command),
        },
    )


def refuse_model_site_url(url: object, command: str = "download") -> None:
    """Raise the hand-off error when *url* is on a model site; otherwise do nothing."""
    if model_site_for_url(url) is not None:
        raise manual_download_error(str(url), command)


def manual_download_prompt(site: ModelSite) -> str:
    """Wording for the interactive flows, which go on to ask for the file's path."""
    return (
        f"platecli does not download from {site.name}. "
        "Open the page in your browser, download the file there, then enter the path of the downloaded file."
    )
