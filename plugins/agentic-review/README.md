# Agentic Review

Review local code changes and software design documents using risk tiers, deterministic checks, adversarial analysis, and evidence-backed findings.

Version 0.2.0 adapts [Adversarial Review](https://arxiv.org/pdf/2608.18167). A reviewer identifies potential defects. A critic checks each claim against the same source and looks for omissions. The report distinguishes direct counterevidence from unresolved questions. When delegation is unavailable, the report identifies the single-agent fallback.

Reviews are read-only by default. If you also request fixes, the coordinator edits between reviews and records which version was checked.

## Usage

Install `agentic-review` from this repository's `jiusi-agent-plugins` Codex marketplace, then ask:

- `Use $agentic-review to review my staged and unstaged changes against HEAD.`
- `Use $agentic-review to review this design document and check its claims against the code.`
- `Use $agentic-review to review my staged changes, fix confirmed defects and review the resulting working tree.`

The skill covers working-tree changes, commits, branches, and design documents. It reports evidence, uncertainty, and human decision points. See [DESIGN.md](DESIGN.md) for the review model and [SKILL.md](skills/agentic-review/SKILL.md) for the workflow.

## Contents

- `.codex-plugin/plugin.json`: Codex manifest and display metadata.
- `skills/agentic-review/`: Skill instructions, agent metadata, and review references.
- `skills/agentic-review/scripts/review_inventory.py`: Python helper for review inventory; run with `--help` for supported arguments.

The inventory helper uses the Python standard library and Git for repository inspection.
