"""Inject asset agent."""

import glob
import logging
import pathlib
import urllib.parse

from google.protobuf import message as protobuf_message
from ostorlab.agent import agent
from ostorlab.agent.message import message as agent_message
from rich import logging as rich_logging

from agent import repository_archive
from agent.providers import base, git, registry, token
from agent.providers import errors as provider_errors

ASSET_DIR = "/asset/"
RAW_PATTERN = "asset.binproto_"
SELECTOR_PATTERN = "/asset/selector.txt_"
REPOSITORY_SELECTOR = "v3.asset.repository"
REPOSITORY_ARCHIVE_SELECTOR = "v3.asset.file.repository_archive"
RISK_SELECTOR = "v3.report.risk"
SHARED_VOLUME_DIR = "/code"

# Before Ostorlab version 0.3.1 (including).
ASSET_RAW_PATH = "/tmp/asset.binproto"
ASSET_SELECTOR_PATH = "/tmp/asset_selector.txt"

# RabbitMQ priority of an injected risk, by rating: the priorities the threat intelligence agent uses for the risks it
# emits, so injected risks (for example a deep scan rerun) are consumed critical first, like the risks of a first run.
# Any other rating gets DEFAULT_RISK_PRIORITY, below low.
RISK_RATING_PRIORITY: dict[str, int] = {
    "CRITICAL": 4,
    "HIGH": 3,
    "MEDIUM": 2,
    "LOW": 1,
}
# Valid risk ratings that carry no priority: they get DEFAULT_RISK_PRIORITY without a warning.
RISK_RATINGS_WITHOUT_PRIORITY: frozenset[str] = frozenset(
    {"POTENTIALLY", "HARDENING", "SECURE", "IMPORTANT", "INFO"}
)
# The priority RabbitMQ applies to a message sent without one.
DEFAULT_RISK_PRIORITY = 0

logging.basicConfig(
    format="%(message)s",
    datefmt="[%X]",
    level="INFO",
    handlers=[rich_logging.RichHandler(rich_tracebacks=True)],
    force=True,
)
logger = logging.getLogger(__name__)


class AgentInjectAsset(agent.Agent):
    """Agent Inject Asset."""

    def start(self) -> None:
        if pathlib.Path(ASSET_RAW_PATH).exists():
            self._legacy_emit_assets()
        else:
            self._emit_assets()

    def _legacy_emit_assets(self) -> None:
        """Asset injection as done by Ostorlab version 0.3.1 and before."""
        try:
            with (
                open(ASSET_RAW_PATH, "rb") as asset_raw_o,
                open(ASSET_SELECTOR_PATH, "r", encoding="utf-8") as asset_selector_o,
            ):
                asset = asset_raw_o.read()
                selector = asset_selector_o.read()
                self._emit_asset(selector=selector, asset=asset)
        except FileNotFoundError as e:
            logger.error("expected asset files are not found: %s", e)
            raise

    def _emit_assets(self) -> None:
        """Asset injection as done in all new versions."""
        try:
            for raw_asset_path in glob.glob(f"{ASSET_DIR}{RAW_PATTERN}*"):
                asset_id = raw_asset_path.split("_", 1)[1]
                asset_selector_path = f"{SELECTOR_PATTERN}{asset_id}"
                with (
                    open(raw_asset_path, "rb") as asset_raw_o,
                    open(
                        asset_selector_path, "r", encoding="utf-8"
                    ) as asset_selector_o,
                ):
                    asset = asset_raw_o.read()
                    selector = asset_selector_o.read()
                    self._emit_asset(selector=selector, asset=asset)
        except FileNotFoundError as e:
            logger.error("expected asset files are not found: %s", e)
            raise

    def _emit_asset(self, selector: str, asset: bytes) -> None:
        """Emit a single asset, checking out repository assets beforehand."""
        selector = selector.strip()
        if selector == REPOSITORY_SELECTOR:
            try:
                self._checkout_repository(asset)
            except provider_errors.CloneError as e:
                logger.error("skipping repository asset: %s", e)
                return
        elif selector == REPOSITORY_ARCHIVE_SELECTOR:
            try:
                self._persist_repository_archive(asset)
            except provider_errors.ArchiveDownloadError as e:
                logger.error("skipping repository archive asset: %s", e)
                return

        message_priority: int | None = None
        if selector == RISK_SELECTOR:
            message_priority = _risk_message_priority(asset)

        logger.info("injecting asset of size %d to selector %s", len(asset), selector)
        self.emit_raw(selector=selector, raw=asset, message_priority=message_priority)

    def _authenticate_if_needed(
        self, ref: base.RepositoryCheckoutRequest, cloner: base.RepositoryCloner
    ) -> None:
        """Injects authentication token into ref if the repository is private."""
        if git.is_public_repository(ref.repository_url) is False:
            has_embedded_credentials = (
                urllib.parse.urlparse(ref.repository_url).username is not None
            )

            # Attempt to fetch a platform token if not embedded and API keys are available
            if cloner.PROVIDER_NAME is not None and has_embedded_credentials is False:
                api_url = self.args.get("api_reporting_engine_base_url")
                api_key = self.args.get("reporting_engine_api_key")

                if api_url is not None and api_key is not None:
                    fetched_token = token.fetch_platform_token(
                        api_url, api_key, cloner.PROVIDER_NAME
                    )
                    if fetched_token is not None:
                        ref.token = fetched_token

            if ref.token is None and has_embedded_credentials is False:
                raise provider_errors.MissingCredentialsError(
                    f"Credentials are required for private repository {git.redact_url(ref.repository_url)}"
                )

    def _checkout_repository(self, asset: bytes) -> None:
        """Clone the repository asset onto the shared scan volume.

        Raises `CloneError` (or a subclass) when the repository cannot be
        checked out.
        """
        repository_message = agent_message.Message.from_raw(REPOSITORY_SELECTOR, asset)

        # Enums are usually parsed as strings or integers.
        provider = repository_message.data.get("provider")

        ref = base.RepositoryCheckoutRequest(
            repository_url=repository_message.data.get("repository_url", ""),
            commit_hash=repository_message.data.get("commit_hash", ""),
            provider=provider,
        )
        if ref.repository_url == "" or ref.commit_hash == "":
            raise provider_errors.CloneError(
                "repository asset is missing repository_url or commit_hash"
            )

        cloner = registry.cloner_for_url(ref.repository_url, ref.provider)

        # If the repository is public (or URL already contains working credentials), we do not need to fetch a token.
        self._authenticate_if_needed(ref, cloner)

        cloner.clone(ref, SHARED_VOLUME_DIR)
        logger.info(
            "checked out %s into %s",
            git.redact_url(ref.repository_url),
            SHARED_VOLUME_DIR,
        )

    def _persist_repository_archive(self, asset: bytes) -> None:
        """Extract the repository archive asset onto the shared scan volume.

        The archive is downloaded from `content_url`, or extracted directly from
        embedded `content` bytes. A scan carries a single asset here, so both land
        in `SHARED_VOLUME_DIR` directly, the same way `_checkout_repository` does.

        Raises `ArchiveDownloadError` when the archive cannot be extracted.
        """
        archive_message = agent_message.Message.from_raw(
            REPOSITORY_ARCHIVE_SELECTOR, asset
        )
        content_url = archive_message.data.get("content_url")
        content = archive_message.data.get("content")

        if content_url is not None and content_url != "":
            repository_archive.download_archive(content_url, SHARED_VOLUME_DIR)
        elif content is not None and content != b"":
            repository_archive.extract_content(content, SHARED_VOLUME_DIR)
        else:
            raise provider_errors.ArchiveDownloadError(
                "repository archive asset is missing both content and content_url"
            )

        logger.info("extracted repository archive into %s", SHARED_VOLUME_DIR)


def _risk_message_priority(asset: bytes) -> int:
    """Return the RabbitMQ priority of a raw risk message from its rating.

    A risk that cannot be decoded or carries a rating without priority keeps the default priority, so the risk is still
    injected, as it was before priorities were set.
    """
    try:
        risk_message = agent_message.Message.from_raw(RISK_SELECTOR, asset)
    except protobuf_message.DecodeError:
        logger.warning(
            "could not decode the risk asset, injecting it with the default priority"
        )
        return DEFAULT_RISK_PRIORITY

    rating = str(risk_message.data.get("rating", ""))
    normalized_rating = rating.strip().upper()
    priority = RISK_RATING_PRIORITY.get(normalized_rating)
    if priority is not None:
        return priority
    if normalized_rating in RISK_RATINGS_WITHOUT_PRIORITY:
        logger.debug(
            "risk rating %r carries no priority, injecting the risk with the default priority",
            rating,
        )
    else:
        logger.warning(
            "unknown risk rating %r, injecting the risk with the default priority",
            rating,
        )
    return DEFAULT_RISK_PRIORITY


if __name__ == "__main__":
    logger.info("starting agent ...")
    AgentInjectAsset.main()
