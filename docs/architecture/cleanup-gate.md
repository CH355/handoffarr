# Cleanup Gate

Status: implemented. This note records the single authorisation point for
torrent deletion and the one behaviour that changed.

## Problem

`app/cleanup_execution.py::_precheck` held every eligibility rule for deleting a
retained torrent, but the execution engine bypassed all of them:
`RemoveTorrentAction.execute` called `qbittorrent.delete_torrents(...)` and
`db.remove_qbittorrent_torrents(...)` directly. A job approved through
`POST /api/execution-engine/jobs/{id}/approve` could therefore delete a torrent
that had no review candidate, the wrong hash, a risky review class, weak match
evidence, no verified library copy, or while `cleanup_execution.enabled` was
false.

## Design

`app/cleanup_gate.py` owns the rules. It is dependency-injected and imports
neither `app.db` nor `httpx`:

```python
CleanupGate(
    candidate_source=...,   # candidate_for(media_id) -> dict | None
    torrent_client=...,     # torrent_status(qbit_hash) -> dict
    config=...,
    require_execution_enabled=False,
    require_single_item_opt_in=False,
).check(media_id, qbit_hash, confirmation) -> Verdict
```

`Verdict` is a frozen dataclass carrying `ok`, `blocked_reasons`, `reasons`,
the resolved `candidate`, the live `torrent` evidence (`torrent_present` is
separate so the legacy `qbit_live` payload keeps its exact key set), the
resolved `config`, and the input `media_id`/`qbit_hash`. `ok` is true only when
`blocked_reasons` is empty; every caller must treat anything else as a refusal.

Rules, in the order they are evaluated, with their unchanged reason strings:

1. `Confirmation phrase must be exactly '<phrase>'.`
2. `Configuration must limit cleanup execution to one item per request.`
3. `cleanup_execution.enabled is false.` (only with `require_execution_enabled`)
4. `cleanup_execution.allow_single_item_execution is false.` (only with
   `require_single_item_opt_in`)
5. `No cleanup review candidate exists for the supplied media_id.`
6. `Supplied qbit_hash does not match the candidate torrent hash.`
7. `Candidate review_class is <x>; only <y> is allowed.`
8. `Match strength <x> is not allowed for execution.`
9. `Library file is not verified as present.`
10. `Retained qBittorrent item is not currently present.`
11. `Candidate has risk reasons and cannot be executed.`

Rules 3 and 4 are opt-in so the existing cleanup precheck keeps producing
exactly the evidence it produced before; the HTTP cleanup path still applies
those two checks in `cleanup_execution.execute`, where they always lived.

## Wiring

- `app/cleanup_execution.py` keeps the adapters that touch I/O:
  `ReviewCandidateSource` (reads the evidence snapshot / `db` and calls
  `build_cleanup_review`) and `QbittorrentTorrentClient` (wraps
  `qbittorrent.fetch_torrents_raw`). `cleanup_gate(config, ...)` wires a gate
  for the cleanup endpoints, `execution_gate(config)` wires one that also
  requires execution to be enabled and single-item execution to be allowed.
- `_precheck` is now a thin delegation that returns
  `Verdict.as_precheck_evidence()`, so `/api/cleanup/execute`,
  `/api/cleanup/execute/batch`, `/api/cleanup/execute/dry-run` and the three
  existing `_precheck` call sites are unchanged.
- `RemoveTorrentAction.execute` builds a gate (`execution_gate`, or an injected
  one), checks `media_id`/`torrent_hash`/`confirmation` from the action params,
  and returns `{"error": "CleanupGate blocked torrent removal: ...",
  "blocked": True, "blocking_reasons": [...]}` without touching
  `delete_torrents` or `db.remove_qbittorrent_torrents` when the verdict is
  blocked. The success payload is unchanged.

## The one behaviour change

The execution engine no longer deletes on its own authority. `RemoveTorrent`
now requires `media_id` and a matching `confirmation` phrase in its action
params, plus a live safe cleanup candidate, and it refuses while
`cleanup_execution.enabled` or `allow_single_item_execution` is false. There is
no fallback, no bypass flag, and no phrase synthesis inside the action: a
missing phrase is a block. The manual `/api/torrents/remove-dead` endpoint is
untouched and keeps its own current-snapshot validation; it is a separate path,
not part of the cleanup gate.

## Verification

- `tests/test_cleanup_gate.py` (unittest, fully offline with fakes) covers wrong
  phrase, execution disabled, disallowed review class, insufficient match
  strength, missing library presence, hash mismatch, missing hash, torrent
  already gone, torrent client failure, missing candidate, the single-item
  config rule, precheck shape/reason parity, the existing execute path's
  blocking and allowed paths, and `RemoveTorrentAction` refusing on blocked
  verdicts with no delete or db call.
- The gate-backed `_precheck` was diffed against the `HEAD` implementation over
  2304 combinations of candidate state, config, torrent state, hash input,
  action, and confirmation: identical output in every case.
