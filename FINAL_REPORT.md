# Refactor-loop campaign O9 — the order page — final report

Stopped by the user on 2026-12-15 after iteration 3, with the round-1 plan fully worked (8/8). Not a converged
exit: no second survey round was run.

- Campaign: O9 (order page, narrow scope as O7/O8). UPSTREAM 2eb4904f8, BASE `o9/refactor-base` ad53ee239.
- Iterations run: 3 of 8. Survey rounds: 1 of 3. Commits: 3 (one per iteration). Tags: o9/refactor-base, o9/loop-1..3.
- Why the loop ended: user stop (neither converged, MAX_ROUNDS nor MAX_ITER).

## User-approved behavior changes (BASELINE-CHANGELOG.md)
- T-220 cancel a preparation: when Books deletes it but answers late, the cancel counts as done and the
  "sheet printed" stamp is cleared; the stamp delete can no longer turn a done Books delete into an error.
- T-221 + T-230 delete a parcel whose picklist also feeds another parcel: a marker is written before the package
  delete; whenever the delete removed the parcel in Books but a later step did not finish, holding Delete again
  finishes it (fresh or stale version), deleting the picklist when nothing else is packed. Wider rule approved
  2026-12-15 after two failed verifies.
- T-222 order edit copied to its quote: a Zoho 429 opens the board's rate-limit back-off window.
- T-223 an order with the same item on two lines: the quote copy is skipped instead of written with one line's
  figures (also: "skipped" instead of "failed" for a busy quote, nothing_changed on an unchanged re-save).

## Round 1 findings by auditor
| auditor | filed | DONE | BLOCKED | WONTFIX | triaged |
|---|---|---|---|---|---|
| audit-security | 0 | 0 | 0 | 0 | 0 |
| audit-robustness | 4 | 4 | 0 | 0 | 0 |
| audit-cleanliness | 0 | 0 | 0 | 0 | 5 (T-215..T-219) |
| audit-tests | 3 | 3 | 0 | 0 | 3 (T-227..T-229) |
| survey (orchestrator review, user decision) | 1 (T-230) | 1 | 0 | 0 | 0 |

Triaged, never worked (full evidence in TRIAGE.md; promote with `plan.py promote <id> --iteration N`):
T-215 edit_lines re-inlines checked_quantity; T-216 edit_lines is ~190 lines; T-217 quote kept-fields tuple
duplicated; T-218 prep-stamp delete written three times (now two after T-220); T-219 DISCOUNT_OK regex duplicate;
T-227 _mirror_on_quote skipped/dropped-line/negative-rate branches untested; T-228 cancel-a-preparation hold
button has no frontend test; T-229 _retainers malformed-credit fallback untested.

## Gates
- Coverage (scoped statements): backend 98.92% -> 99.13%; frontend 97.31% -> 97.31% (no frontend change).
- known_broken: none before, none after. Load flakes seen (all pass alone, none in the diff):
  test_scheduler_watchdog, test_filament_setting_overrides_3878, test_stl_thumbnail_off_loop, frontend
  PrintModal / FileManagerVariant* / OrderHandoverBar + OrderPackFlow "sends one request" tests.
- Snapshot probes: 38/38 matching at every verify. SURFACE.md: unchanged.
- Backend suite at the last verify: 34325 passed, 1 load flake. +471 test lines, 0 removed.
- Verifier verdicts: iteration 1 PASS; iteration 2 FAIL, FAIL, PASS; iteration 3 PASS.

## Left for humans
- No task OPEN, BLOCKED or WONTFIX. 8 triaged items above.
- Residual risks named by the last verifier (not regressions):
  (a) a shared-picklist parcel delete that Books REFUSES leaves its marker; if that parcel later leaves Books
      another way, a stale empty delete request resumes the picklist step instead of being refused;
  (b) cancel-a-preparation timeout branch: if the refreshed order is no longer stored, OrderNotOnBoard replaces
      the Zoho error;
  (c) two order lines with no item id count as a repeated item for T-223.
- The parcel-delete retry paths are not covered by the goldens (unit tests only), and none of the five approved
  changes has been exercised against the real Zoho Books.
- The shared stamp-delete warning still reads "bookkeeping after a parcel failed" on the cancel path.
- Not surveyed this campaign: order_board_sync/_pass.py, _recompute.py, _retainers.py, the counter-pay and
  deposit frontend changes (auditors skimmed them and said so).
