# Adversarial review

The coordinator owns scope, version tracking and the final report. Use the risk tier to scale the depth of inspection. Keep the same evidence rules at every tier.

## Prepare one version

Identify the target by revision and baseline, or capture the exact working diff and relevant untracked content, plan or document in context. Include the request, constraints, repository instructions, related contracts and callers, relevant review lenses, available checks, exclusions and changes since the last version. Give both roles this same material plus the review history for this version. If the source changes during a round, discard stale judgments and restart on the new version or report the interruption.

Send the following assignments sequentially to fresh subagents with read-only access. Each returns text only and must not delegate. If delegation is unavailable or prohibited, perform the two assignments as separate passes over the source. Label this mode `single-agent`, including any partial fallback. It cannot establish independent agreement.

## Reviewer assignment

Inspect the artifact against the requirements. Trace concrete failure paths and check for guards, relevant tests and counterexamples. Return a complete candidate list with stable IDs, priority, location, observed behavior, trigger, consequence, remedy and verification. For a design, cite a section and the requirement or implementation it conflicts with. If empty, describe which paths or assumptions you checked and what remains unknown. On later rounds include a short disposition and citation for each challenged or removed ID.

## Critic assignment

Read the source yourself. Try to refute each claim by tracing its inputs, preconditions and controlling contract. Check whether the proposed remedy would address the failure. Audit omissions separately, including when the reviewer found nothing. Return one verdict per ID and one for coverage. Give a location and rationale for agreement, and identify the precise missing fact for uncertainty. Use these rules for the next reviewer response.

| Verdict | Critic supplies | Reviewer action |
|---|---|---|
| `AGREE` | Supporting evidence and the countercheck performed | Preserve the claim unchanged. |
| `DISAGREE EVIDENCE` | A specific source location and how it contradicts the claim or demonstrates an omission | Trace the cited path. Correct, withdraw or add the finding, or show with a citation why the objection fails. |
| `DISAGREE CONCERN` | A questionable premise without direct counterevidence | Cite the changed lines or design clause and supporting context that confirm or refute the premise. Keep or drop accordingly. If undecidable, record the question and evidence needed. |

For example, if F1 says an empty list reaches an index operation, a cited early return on every path is counterevidence. A guess that callers always supply elements is a concern. Check the caller contract before withdrawing F1.

## Coordinate the exchange

1. Count one round after receiving both outputs. Require explicit agreement on the entire current list, coverage and any withdrawals to converge. Missing verdicts, unsupported agreement and silence leave the review incomplete.
2. On disagreement, pass the critique back for a complete revised review, then obtain a fresh critique. Preserve IDs across rounds. Never resolve a dispute by vote or by deleting a claim just to obtain agreement.
3. Stop after five rounds per version. If still disputed, report established findings separately from unresolved IDs, competing evidence and the smallest deciding check. Do not apply disputed changes. Report an interrupted exchange as incomplete.
4. Reserve `first-pass clean` for an independent first review with zero findings, immediate critic agreement and no unresolved objections. A later empty consensus is `converged after discussion`. Neither status grants release authority.

## When the user also requests changes

For review alone, return the report after the exchange. For a requested plan-and-implementation workflow, review the plan first, then the implementation separately. Include cause, proposed approach, alternatives, risks and affected files in the plan. Keep it in context unless a file is requested.

Only the coordinator edits, only after convergence, and only within the authorized scope. Address supported findings, record what changed and why, then start a fresh review on the new version. If discussion clears every finding, repeat with fresh roles on the unchanged source without manufacturing an edit. Stop on first-pass clean. Limit each phase to two review cycles including the initial cycle. If the limit is reached, evidence is missing or independent review is unavailable, state what remains unverified and surface any pending decision. Never carry a clean result across edits or claim an unreviewed edit was checked.
