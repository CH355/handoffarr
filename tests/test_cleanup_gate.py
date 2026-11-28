"""Offline tests for the single CleanupGate and the execution-engine delete path.

Everything here runs with fakes: no qBittorrent, no HTTP, no real deletes.
"""

from unittest import TestCase
from unittest.mock import patch

from app.cleanup_execution import _precheck
from app.cleanup_gate import CleanupGate
from app.config import Config
from app.execution_engine.actions import RemoveTorrentAction

MEDIA_ID = "media-1"
QBIT_HASH = "abcdef0123456789abcdef0123456789abcdef01"
CONFIRMATION = f"DELETE SAFE CANDIDATE {MEDIA_ID}"


class FakeCandidateSource:
    """Returns canned cleanup review candidates and records lookups."""

    def __init__(self, candidates: dict[str, dict] | None = None):
        self._candidates = {str(k): v for k, v in (candidates or {}).items()}
        self.lookups: list[str] = []

    def candidate_for(self, media_id: str):
        self.lookups.append(str(media_id))
        return self._candidates.get(str(media_id))


class FakeTorrentClient:
    """Reports torrent state and records any delete attempt (the gate never deletes)."""

    def __init__(self, present: bool = True, status: dict | None = None):
        self.present = present
        self._status = status
        self.lookups: list[str] = []
        self.delete_calls: list[tuple] = []

    def torrent_status(self, qbit_hash: str) -> dict:
        self.lookups.append(qbit_hash)
        if self._status is not None:
            return dict(self._status)
        if self.present:
            return {
                "present": True,
                "ok": True,
                "hash": str(qbit_hash).lower(),
                "name": "Example.Movie.2024.1080p",
                "state": "uploading",
                "save_path": "/downloads/complete",
            }
        return {
            "present": False,
            "ok": True,
            "hash": str(qbit_hash).lower(),
            "error": "torrent not present",
        }

    def delete(self, *hashes: str) -> None:  # pragma: no cover - must never be reached
        self.delete_calls.append(hashes)


def make_candidate(**overrides) -> dict:
    candidate = {
        "media_id": MEDIA_ID,
        "media_title": "Example Movie",
        "torrent_hash": QBIT_HASH,
        "qbit_hash": QBIT_HASH,
        "review_class": "Safe Review Candidate",
        "match_strength": "Exact Library Path Match",
        "library_file_exists": True,
        "risk_reasons": [],
        "recoverable_bytes": 1024,
    }
    candidate.update(overrides)
    return candidate


def enabled_config(**execution_overrides) -> Config:
    return Config(
        {
            "cleanup_execution": {
                "enabled": True,
                "allow_single_item_execution": True,
                **execution_overrides,
            }
        },
        "/tmp/handoffarr-test-config.yaml",
        True,
    )


def disabled_config() -> Config:
    return Config(
        {"cleanup_execution": {"enabled": False, "allow_single_item_execution": False}},
        "/tmp/handoffarr-test-config.yaml",
        True,
    )


class CleanupGateTests(TestCase):
    def build_gate(
        self,
        *,
        candidate: dict | None = None,
        torrent_client: FakeTorrentClient | None = None,
        config: Config | None = None,
        require_execution_enabled: bool = True,
        require_single_item_opt_in: bool = True,
    ) -> CleanupGate:
        resolved = make_candidate() if candidate is None else candidate
        self.source = FakeCandidateSource({MEDIA_ID: resolved})
        self.client = torrent_client or FakeTorrentClient()
        return CleanupGate(
            candidate_source=self.source,
            torrent_client=self.client,
            config=config or enabled_config(),
            require_execution_enabled=require_execution_enabled,
            require_single_item_opt_in=require_single_item_opt_in,
        )

    def assert_blocked(self, verdict, reason: str) -> None:
        self.assertFalse(verdict.ok)
        self.assertIn(reason, verdict.blocked_reasons)
        self.assertEqual(self.client.delete_calls, [])

    def test_allowed_when_every_rule_passes(self):
        gate = self.build_gate()

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.blocked_reasons, [])
        self.assertIsNotNone(verdict.candidate)
        self.assertEqual(verdict.candidate["media_id"], MEDIA_ID)
        self.assertEqual(verdict.torrent["state"], "uploading")
        self.assertTrue(verdict.torrent_present)
        self.assertNotIn("present", verdict.torrent)
        self.assertEqual(self.client.delete_calls, [])

    def test_wrong_confirmation_phrase_blocks(self):
        gate = self.build_gate()

        verdict = gate.check(
            MEDIA_ID, QBIT_HASH, f"DELETE SAFE CANDIDATE {MEDIA_ID}-typo"
        )

        self.assert_blocked(
            verdict,
            f"Confirmation phrase must be exactly 'DELETE SAFE CANDIDATE {MEDIA_ID}'.",
        )
        self.assertIsNotNone(verdict.candidate)

    def test_dry_run_uses_dry_run_phrase(self):
        gate = self.build_gate(
            require_execution_enabled=False, require_single_item_opt_in=False
        )

        wrong = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION, action="Dry Run")
        right = gate.check(
            MEDIA_ID,
            QBIT_HASH,
            f"DRY RUN CLEANUP {MEDIA_ID}",
            action="Dry Run",
        )

        self.assert_blocked(
            wrong,
            f"Confirmation phrase must be exactly 'DRY RUN CLEANUP {MEDIA_ID}'.",
        )
        self.assertTrue(right.ok)

    def test_execution_disabled_blocks(self):
        gate = self.build_gate(config=disabled_config())

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(verdict, "cleanup_execution.enabled is false.")
        self.assert_blocked(
            verdict, "cleanup_execution.allow_single_item_execution is false."
        )

    def test_execution_disabled_without_single_item_opt_in(self):
        gate = self.build_gate(
            config=disabled_config(),
            require_single_item_opt_in=False,
        )

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(verdict, "cleanup_execution.enabled is false.")
        self.assertNotIn(
            "cleanup_execution.allow_single_item_execution is false.",
            verdict.blocked_reasons,
        )

    def test_disallowed_review_class_blocks(self):
        gate = self.build_gate(
            candidate=make_candidate(review_class="Risky Review Candidate")
        )

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(
            verdict,
            "Candidate review_class is Risky Review Candidate; only "
            "Safe Review Candidate is allowed.",
        )

    def test_insufficient_match_strength_blocks(self):
        gate = self.build_gate(
            candidate=make_candidate(match_strength="Title Only Match")
        )

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(
            verdict,
            "Match strength Title Only Match is not allowed for execution.",
        )

    def test_missing_library_presence_blocks(self):
        gate = self.build_gate(candidate=make_candidate(library_file_exists=False))

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(verdict, "Library file is not verified as present.")

    def test_risk_reasons_block(self):
        gate = self.build_gate(
            candidate=make_candidate(risk_reasons=["Import success evidence is incomplete."])
        )

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(
            verdict, "Candidate has risk reasons and cannot be executed."
        )

    def test_hash_mismatch_blocks(self):
        gate = self.build_gate()

        verdict = gate.check(MEDIA_ID, "0" * 40, CONFIRMATION)

        self.assert_blocked(
            verdict, "Supplied qbit_hash does not match the candidate torrent hash."
        )
        # The gate still asks the torrent client about the supplied hash, never deletes.
        self.assertEqual(self.client.lookups, ["0" * 40])
        self.assertEqual(self.client.delete_calls, [])

    def test_missing_hash_blocks(self):
        gate = self.build_gate()

        verdict = gate.check(MEDIA_ID, "", CONFIRMATION)

        self.assert_blocked(
            verdict, "Supplied qbit_hash does not match the candidate torrent hash."
        )

    def test_torrent_already_gone_blocks(self):
        gate = self.build_gate(torrent_client=FakeTorrentClient(present=False))

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(
            verdict, "Retained qBittorrent item is not currently present."
        )
        self.assertFalse(verdict.torrent_present)
        self.assertEqual(
            verdict.torrent, {"ok": True, "hash": QBIT_HASH, "error": "torrent not present"}
        )

    def test_torrent_client_failure_blocks(self):
        gate = self.build_gate(
            torrent_client=FakeTorrentClient(
                status={"present": False, "ok": False, "error": "login failed"}
            )
        )

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(
            verdict, "Retained qBittorrent item is not currently present."
        )
        self.assertEqual(verdict.torrent, {"ok": False, "error": "login failed"})

    def test_no_candidate_blocks_before_torrent_lookup(self):
        self.source = FakeCandidateSource({})
        self.client = FakeTorrentClient()
        gate = CleanupGate(
            candidate_source=self.source,
            torrent_client=self.client,
            config=enabled_config(),
        )

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(
            verdict, "No cleanup review candidate exists for the supplied media_id."
        )
        self.assertIsNone(verdict.candidate)
        self.assertEqual(verdict.torrent, {})
        self.assertEqual(self.client.lookups, [])

    def test_single_item_config_rule_is_preserved(self):
        gate = self.build_gate(
            config=enabled_config(max_items_per_request=5),
            require_execution_enabled=False,
            require_single_item_opt_in=False,
        )

        verdict = gate.check(MEDIA_ID, QBIT_HASH, CONFIRMATION)

        self.assert_blocked(
            verdict,
            "Configuration must limit cleanup execution to one item per request.",
        )


class PrecheckDelegationTests(TestCase):
    """The legacy _precheck must keep its dict shape and its reason strings."""

    def _precheck(self, *, confirmation: str, torrents: tuple):
        with patch(
            "app.cleanup_execution.build_cleanup_review",
            return_value=[make_candidate()],
        ), patch(
            "app.cleanup_execution.qbittorrent.fetch_torrents_raw",
            return_value=torrents,
        ):
            return _precheck(
                action="Execute",
                media_id=MEDIA_ID,
                qbit_hash=QBIT_HASH,
                confirmation=confirmation,
                cleanup_events=[],
                import_events=[],
                library_artifacts=[],
                traces=[],
                config=enabled_config(),
            )

    def test_allowed_precheck_keeps_legacy_shape(self):
        precheck = self._precheck(
            confirmation=CONFIRMATION,
            torrents=(
                True,
                None,
                [
                    {
                        "hash": QBIT_HASH,
                        "name": "Example.Movie.2024.1080p",
                        "state": "uploading",
                        "save_path": "/downloads/complete",
                    }
                ],
            ),
        )

        self.assertEqual(
            set(precheck),
            {"allowed", "reasons", "blocking_reasons", "candidate", "qbit_live", "config"},
        )
        self.assertTrue(precheck["allowed"])
        self.assertEqual(precheck["blocking_reasons"], [])
        self.assertEqual(
            precheck["reasons"],
            [
                "Candidate is a Safe Review Candidate.",
                "Match strength Exact Library Path Match is allowed.",
                "Library file is verified present.",
                "Retained qBittorrent item is currently present.",
            ],
        )
        self.assertEqual(
            precheck["qbit_live"],
            {
                "ok": True,
                "hash": QBIT_HASH,
                "name": "Example.Movie.2024.1080p",
                "state": "uploading",
                "save_path": "/downloads/complete",
            },
        )
        self.assertEqual(precheck["config"]["enabled"], True)

    def test_blocked_precheck_keeps_legacy_reason(self):
        precheck = self._precheck(confirmation="nope", torrents=(True, None, []))

        self.assertFalse(precheck["allowed"])
        self.assertEqual(
            precheck["blocking_reasons"],
            [
                f"Confirmation phrase must be exactly 'DELETE SAFE CANDIDATE {MEDIA_ID}'.",
                "Retained qBittorrent item is not currently present.",
            ],
        )
        self.assertEqual(
            precheck["qbit_live"],
            {"ok": True, "hash": QBIT_HASH, "error": "torrent not present"},
        )

    def test_precheck_reports_qbittorrent_failure(self):
        precheck = self._precheck(
            confirmation=CONFIRMATION, torrents=(False, "login failed", [])
        )

        self.assertFalse(precheck["allowed"])
        self.assertEqual(
            precheck["qbit_live"], {"ok": False, "error": "login failed"}
        )


class ExecutePathTests(TestCase):
    """The existing cleanup execution path must keep its eligibility behavior."""

    def _run_execute(self, config: Config):
        from app.cleanup_execution import execute

        with patch(
            "app.cleanup_execution.build_cleanup_review",
            return_value=[make_candidate()],
        ), patch(
            "app.cleanup_execution.qbittorrent.fetch_torrents_raw",
            return_value=(
                True,
                None,
                [{"hash": QBIT_HASH, "state": "uploading"}],
            ),
        ), patch(
            "app.db.insert_cleanup_execution"
        ) as log_mock, patch(
            "app.cleanup_execution.qbittorrent.delete_torrent_with_files"
        ) as delete_mock:
            result = execute(
                media_id=MEDIA_ID,
                qbit_hash=QBIT_HASH,
                confirmation=CONFIRMATION,
                cleanup_events=[],
                import_events=[],
                library_artifacts=[],
                traces=[],
                config=config,
                post_execute_poll=lambda: None,
            )
        self.logged = log_mock
        return result, delete_mock

    def test_execute_still_deletes_when_every_gate_passes(self):
        from app.cleanup_execution import execute

        with patch(
            "app.cleanup_execution.build_cleanup_review",
            return_value=[make_candidate()],
        ), patch(
            "app.cleanup_execution.qbittorrent.fetch_torrents_raw",
            return_value=(True, None, [{"hash": QBIT_HASH, "state": "uploading"}]),
        ), patch(
            "app.db.insert_cleanup_execution"
        ), patch(
            "app.db.update_cleanup_execution"
        ), patch(
            "app.db.all_cleanup_events", return_value=[]
        ), patch(
            "app.db.all_import_events", return_value=[]
        ), patch(
            "app.db.all_library_artifacts", return_value=[]
        ), patch(
            "app.db.all_traces", return_value=[]
        ), patch(
            "app.cleanup_execution.qbittorrent.delete_torrent_with_files",
            return_value={"ok": True},
        ) as delete_mock:
            result = execute(
                media_id=MEDIA_ID,
                qbit_hash=QBIT_HASH,
                confirmation=CONFIRMATION,
                cleanup_events=[],
                import_events=[],
                library_artifacts=[],
                traces=[],
                config=enabled_config(),
                post_execute_poll=lambda: None,
            )

        self.assertNotEqual(result["execution_status"], "Blocked")
        self.assertEqual(delete_mock.call_count, 1)
        self.assertEqual(delete_mock.call_args.args[1], QBIT_HASH)

    def test_execute_blocks_when_execution_disabled(self):
        result, delete_mock = self._run_execute(disabled_config())

        self.assertEqual(result["execution_status"], "Blocked")
        self.assertIn(
            "cleanup_execution.enabled is false.",
            result["precheck_evidence"]["blocking_reasons"],
        )
        delete_mock.assert_not_called()

    def test_execute_blocks_without_single_item_opt_in(self):
        result, delete_mock = self._run_execute(
            enabled_config(allow_single_item_execution=False)
        )

        self.assertEqual(result["execution_status"], "Blocked")
        self.assertEqual(
            result["precheck_evidence"]["blocking_reasons"],
            ["cleanup_execution.allow_single_item_execution is false."],
        )
        delete_mock.assert_not_called()


class RemoveTorrentActionTests(TestCase):
    def _blocking_gate(
        self,
        config: Config,
        *,
        candidate: dict | None = None,
        **gate_kwargs,
    ) -> CleanupGate:
        self.source = FakeCandidateSource(
            {MEDIA_ID: candidate if candidate is not None else make_candidate()}
        )
        self.client = FakeTorrentClient()
        return CleanupGate(
            candidate_source=self.source,
            torrent_client=self.client,
            config=config,
            **gate_kwargs,
        )

    def test_refuses_when_execution_disabled(self):
        config = disabled_config()
        gate = self._blocking_gate(
            config, require_execution_enabled=True, require_single_item_opt_in=True
        )
        action = RemoveTorrentAction(config, gate=gate)

        with patch("app.collectors.qbittorrent.delete_torrents") as delete_mock, patch(
            "app.db.remove_qbittorrent_torrents"
        ) as remove_mock:
            output = action.execute(
                QBIT_HASH,
                {"delete_files": True, "media_id": MEDIA_ID, "confirmation": CONFIRMATION},
            )

        self.assertIn("error", output)
        self.assertTrue(output["blocked"])
        self.assertIn("cleanup_execution.enabled is false.", output["blocking_reasons"])
        delete_mock.assert_not_called()
        remove_mock.assert_not_called()
        self.assertEqual(self.client.delete_calls, [])

    def test_refuses_on_blocked_verdict(self):
        config = enabled_config()
        gate = self._blocking_gate(
            config,
            candidate=make_candidate(review_class="Risky Review Candidate"),
            require_execution_enabled=True,
            require_single_item_opt_in=True,
        )
        action = RemoveTorrentAction(config, gate=gate)

        with patch("app.collectors.qbittorrent.delete_torrents") as delete_mock, patch(
            "app.db.remove_qbittorrent_torrents"
        ) as remove_mock:
            output = action.execute(
                QBIT_HASH,
                {"delete_files": True, "media_id": MEDIA_ID, "confirmation": CONFIRMATION},
            )

        self.assertIn("CleanupGate blocked torrent removal", output["error"])
        self.assertIn(
            "Candidate review_class is Risky Review Candidate; only "
            "Safe Review Candidate is allowed.",
            output["blocking_reasons"],
        )
        delete_mock.assert_not_called()
        remove_mock.assert_not_called()

    def test_refuses_without_confirmation_phrase(self):
        config = enabled_config()
        gate = self._blocking_gate(
            config, require_execution_enabled=True, require_single_item_opt_in=True
        )
        action = RemoveTorrentAction(config, gate=gate)

        with patch("app.collectors.qbittorrent.delete_torrents") as delete_mock, patch(
            "app.db.remove_qbittorrent_torrents"
        ) as remove_mock:
            output = action.execute(
                QBIT_HASH, {"delete_files": True, "media_id": MEDIA_ID}
            )

        self.assertTrue(output["blocked"])
        self.assertIn(
            f"Confirmation phrase must be exactly 'DELETE SAFE CANDIDATE {MEDIA_ID}'.",
            output["blocking_reasons"],
        )
        delete_mock.assert_not_called()
        remove_mock.assert_not_called()

    def test_deletes_once_when_gate_allows(self):
        config = enabled_config()
        gate = self._blocking_gate(
            config, require_execution_enabled=True, require_single_item_opt_in=True
        )
        action = RemoveTorrentAction(config, gate=gate)

        with patch(
            "app.collectors.qbittorrent.delete_torrents",
            return_value={"ok": True},
        ) as delete_mock, patch(
            "app.db.remove_qbittorrent_torrents"
        ) as remove_mock:
            output = action.execute(
                QBIT_HASH,
                {"delete_files": False, "media_id": MEDIA_ID, "confirmation": CONFIRMATION},
            )

        self.assertEqual(output, {"removed": QBIT_HASH, "delete_files": False})
        delete_mock.assert_called_once_with(
            config, [QBIT_HASH], delete_files=False
        )
        remove_mock.assert_called_once_with([QBIT_HASH])

    def test_default_wiring_fails_closed_without_evidence(self):
        """No injected gate: the production wiring must block, not delete."""
        action = RemoveTorrentAction(disabled_config())
        with patch(
            "app.collectors.qbittorrent.delete_torrents"
        ) as delete_mock, patch(
            "app.collectors.qbittorrent.fetch_torrents_raw"
        ) as fetch_mock, patch(
            "app.db.remove_qbittorrent_torrents"
        ) as remove_mock, patch(
            "app.db.all_cleanup_events", return_value=[]
        ), patch(
            "app.db.all_import_events", return_value=[]
        ), patch(
            "app.db.all_library_artifacts", return_value=[]
        ), patch(
            "app.db.all_traces", return_value=[]
        ), patch(
            "app.db.all_cleanup_executions", return_value=[]
        ), patch(
            "app.db.recent_events", return_value=[]
        ):
            output = action.execute(
                QBIT_HASH,
                {
                    "delete_files": True,
                    "media_id": MEDIA_ID,
                    "confirmation": CONFIRMATION,
                },
            )

        self.assertTrue(output["blocked"])
        self.assertIn("cleanup_execution.enabled is false.", output["blocking_reasons"])
        self.assertIn(
            "No cleanup review candidate exists for the supplied media_id.",
            output["blocking_reasons"],
        )
        delete_mock.assert_not_called()
        remove_mock.assert_not_called()
        fetch_mock.assert_not_called()
