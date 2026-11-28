"""Single CleanupGate: the one place that decides whether a torrent delete may run.

Every deletion path must pass through this gate before it touches the torrent
client:

* ``app.cleanup_execution._precheck`` (dry run, single execute, batch execute)
* ``app.execution_engine.actions.RemoveTorrentAction`` (execution engine)

The gate is dependency-injected by design::

    CleanupGate(
        candidate_source=...,   # returns the cleanup review candidate for a media id
        torrent_client=...,     # reports the live state of a torrent
        config=...,
    )

It deliberately imports neither ``app.db`` nor ``httpx``. The adapters that talk
to the database and qBittorrent live in ``app.cleanup_execution`` so the rules
here stay pure and testable offline.

Mode flags:
    require_execution_enabled
        When true the gate also refuses while ``cleanup_execution.enabled`` is
        false. Used by paths that would perform a real delete.
    require_single_item_opt_in
        When true the gate also refuses while
        ``cleanup_execution.allow_single_item_execution`` is false.

Both flags default to false so the existing cleanup precheck keeps producing
exactly the evidence it produced before; the execution-enabled checks for the
HTTP cleanup path remain in ``cleanup_execution.execute`` where they always were.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .config import Config

EXECUTE_ACTION = "Execute"
DRY_RUN_ACTION = "Dry Run"

DEFAULT_ALLOWED_REVIEW_CLASS = "Safe Review Candidate"
DEFAULT_ALLOWED_MATCH_STRENGTHS = (
    "Exact Hash/DownloadId Match",
    "Exact Library Path Match",
    "Filename + Size Match",
)


class CandidateSource(Protocol):
    """Returns the cleanup review candidate for a media id (None when absent)."""

    def candidate_for(self, media_id: str) -> dict[str, Any] | None:
        ...


class TorrentClient(Protocol):
    """Reports the live state of a torrent as a dict.

    Required keys: ``present`` (bool), ``ok`` (bool). Optional: ``hash``,
    ``name``, ``state``, ``save_path``, ``error``.
    """

    def torrent_status(self, qbit_hash: str) -> dict[str, Any]:
        ...


def execution_config(config: "Config") -> dict[str, Any]:
    """Resolve the ``cleanup_execution`` section with the historical defaults."""
    section = config.section("cleanup_execution")
    return {
        "enabled": bool(section.get("enabled", False)),
        "allow_single_item_execution": bool(
            section.get("allow_single_item_execution", False)
        ),
        "allow_batch_execution": bool(section.get("allow_batch_execution", False)),
        "require_confirmation_phrase": bool(
            section.get("require_confirmation_phrase", True)
        ),
        "require_batch_dry_run": bool(section.get("require_batch_dry_run", True)),
        "max_items_per_request": int(section.get("max_items_per_request", 1)),
        "max_batch_items": int(section.get("max_batch_items", 5)),
        "allowed_review_class": section.get(
            "allowed_review_class", DEFAULT_ALLOWED_REVIEW_CLASS
        ),
        "allowed_match_strengths": list(
            section.get(
                "allowed_match_strengths",
                list(DEFAULT_ALLOWED_MATCH_STRENGTHS),
            )
        ),
    }


@dataclass(frozen=True)
class Verdict:
    """Result of a gate check.

    ``ok`` is the only thing a caller may act on; it is true only when
    ``blocked_reasons`` is empty. ``candidate`` is the resolved review
    candidate, ``torrent`` is the live torrent evidence, and ``config`` is the
    resolved cleanup_execution config used for the decision.
    """

    ok: bool
    blocked_reasons: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    candidate: dict[str, Any] | None = None
    torrent: dict[str, Any] = field(default_factory=dict)
    torrent_present: bool = False
    config: dict[str, Any] = field(default_factory=dict)
    media_id: str = ""
    qbit_hash: str = ""

    @property
    def blocked(self) -> bool:
        return not self.ok

    def as_precheck_evidence(self) -> dict[str, Any]:
        """Return the legacy ``_precheck`` dict shape (unchanged key set)."""
        return {
            "allowed": self.ok,
            "reasons": list(self.reasons),
            "blocking_reasons": list(self.blocked_reasons),
            "candidate": self.candidate,
            "qbit_live": dict(self.torrent),
            "config": dict(self.config),
        }


class CleanupGate:
    """Fail-closed eligibility gate for torrent deletion."""

    def __init__(
        self,
        *,
        candidate_source: CandidateSource,
        torrent_client: TorrentClient,
        config: "Config",
        require_execution_enabled: bool = False,
        require_single_item_opt_in: bool = False,
    ):
        self.candidate_source = candidate_source
        self.torrent_client = torrent_client
        self.config = config
        self.require_execution_enabled = require_execution_enabled
        self.require_single_item_opt_in = require_single_item_opt_in

    def check(
        self,
        media_id: str,
        qbit_hash: str,
        confirmation: str,
        *,
        action: str = EXECUTE_ACTION,
        expected_confirmation: str | None = None,
    ) -> Verdict:
        """Decide whether this delete may proceed.

        ``action`` selects the canonical confirmation phrase: ``"Dry Run"``
        derives ``DRY RUN CLEANUP <media_id>``, anything else derives
        ``DELETE SAFE CANDIDATE <media_id>``. ``expected_confirmation``
        overrides the derivation (used by the batch dry run).
        """
        cfg = execution_config(self.config)
        candidate = self.candidate_source.candidate_for(media_id)
        reasons: list[str] = []
        blocking: list[str] = []

        phrase = expected_confirmation or (
            f"DRY RUN CLEANUP {media_id}"
            if action == DRY_RUN_ACTION
            else f"DELETE SAFE CANDIDATE {media_id}"
        )
        if cfg["require_confirmation_phrase"] and confirmation != phrase:
            blocking.append(f"Confirmation phrase must be exactly '{phrase}'.")

        if cfg["max_items_per_request"] != 1:
            blocking.append(
                "Configuration must limit cleanup execution to one item per request."
            )

        if self.require_execution_enabled and not cfg["enabled"]:
            blocking.append("cleanup_execution.enabled is false.")
        if self.require_single_item_opt_in and not cfg["allow_single_item_execution"]:
            blocking.append("cleanup_execution.allow_single_item_execution is false.")

        if candidate is None:
            blocking.append(
                "No cleanup review candidate exists for the supplied media_id."
            )
            return Verdict(
                ok=False,
                blocked_reasons=blocking,
                reasons=reasons,
                candidate=None,
                torrent={},
                torrent_present=False,
                config=cfg,
                media_id=str(media_id or ""),
                qbit_hash=str(qbit_hash or "").lower(),
            )

        supplied_hash = str(qbit_hash or "").lower()
        candidate_hash = str(candidate.get("torrent_hash") or "").lower()
        if not supplied_hash or supplied_hash != candidate_hash:
            blocking.append(
                "Supplied qbit_hash does not match the candidate torrent hash."
            )

        if candidate.get("review_class") != cfg["allowed_review_class"]:
            blocking.append(
                f"Candidate review_class is {candidate.get('review_class')}; only "
                f"{cfg['allowed_review_class']} is allowed."
            )
        else:
            reasons.append("Candidate is a Safe Review Candidate.")

        if candidate.get("match_strength") not in cfg["allowed_match_strengths"]:
            blocking.append(
                f"Match strength {candidate.get('match_strength')} is not allowed "
                "for execution."
            )
        else:
            reasons.append(f"Match strength {candidate.get('match_strength')} is allowed.")

        if not candidate.get("library_file_exists"):
            blocking.append("Library file is not verified as present.")
        else:
            reasons.append("Library file is verified present.")

        torrent = dict(self.torrent_client.torrent_status(supplied_hash) or {})
        torrent_present = bool(torrent.pop("present", False))
        if not torrent_present:
            blocking.append("Retained qBittorrent item is not currently present.")
        else:
            reasons.append("Retained qBittorrent item is currently present.")

        if candidate.get("risk_reasons"):
            blocking.append("Candidate has risk reasons and cannot be executed.")

        return Verdict(
            ok=not blocking,
            blocked_reasons=blocking,
            reasons=reasons,
            candidate=candidate,
            torrent=torrent,
            torrent_present=torrent_present,
            config=cfg,
            media_id=str(media_id or ""),
            qbit_hash=supplied_hash,
        )
