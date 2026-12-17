# Codex plugins repository

This branch packages Codex-ready plugins from this repository under `plugins/`.
The Codex catalog is [`.agents/plugins/marketplace.json`](.agents/plugins/marketplace.json).

## Branch split

- `main`: Claude-oriented source material and original plugin content
- `openai`: Codex-native plugin packaging, hooks, and skill rewrites

## Available plugins

| Plugin | Purpose |
| --- | --- |
| [video-text-extract](plugins/video-text-extract/README.md) | Windows video-link speech extraction with local Whisper large-v3, Qwen 27B and Luna review; title-named TXT and intermediate cleanup |
| [fenbi-exporter](plugins/fenbi-exporter/README.md) | Download Fenbi course attachments and export exercise records with local images, uncertainty marks, favorites, and version snapshots |
| [agentic-review](plugins/agentic-review/README.md) | Risk-tiered code and design review with structured reviewer and critic disagreement |
| [epub-editor](plugins/epub-editor/README.md) | Bidirectional TXT, EPUB, MOBI, HTML, Markdown, AZW3, DOCX, RTF, FB2, and ODT conversion; EPUB metadata, word counts, navigation, figure captions, superscript note references, and cover editing |
| [weread-exporter](plugins/weread-exporter/README.md) | Export personally authorized WeRead books to Markdown with inline illustrations |
| [book-translator](plugins/book-translator/README.md) | EPUB translation into Chinese and Classical Chinese modernization with live research agents, independent drafts, detailed notes, and full review |

Each catalog entry uses a repository-relative `./plugins/<name>` source. Plugins with portable manifests provide a standard root `plugin.json` for Agent Plugins 1.0 clients and a `.codex-plugin/plugin.json` compatibility manifest for the Codex marketplace. Display names and skill paths are kept in sync between the manifests.

The EPUB editor 0.2.0 conversion implementation and all 90 tested directions are documented in the [2026-10-11 validation record](docs/reviews/2026-10-11-ebook-conversion-validation.md).

EPUB editor 0.2.2 retains standard figure captions and source credit spans at `0.85em`, plus resolved note references at `0.75em` with one superscript effect and real link targets. Conversion and layout remain separate: non-EPUB input → new staged EPUB → `epub_editor.py --reading-style standard` → optional target export, with separate JSON reports and any nonzero exit or `issues` blocking the next step. `preserve` keeps layout while adding semantics; metadata-only skips layout. Jiusi-pys/ebooks uses small note markers and Popover for text notes, and the 2026-10-11 local Web reader adaptation now renders package images, captions and image note markers in main, reference and bilingual source panes. That reader change remains undeployed; old imports require reimport, and image layout stays local. Other readers are not guaranteed to show popups. See the [safe command sequence and reader limits](plugins/epub-editor/skills/epub-edit/references/reading-style.md).

The [0.2.1 annotation validation record](docs/reviews/2026-10-11-ebook-annotations-validation.md) separates plugin output, real-engine conversion, and browser evidence. The subsequent [0.2.2 reader adaptation record](docs/reviews/2026-10-11-reader-adaptation-validation.md) documents the applied reader fix, full checks, and isolated browser acceptance using the real importer, IndexedDB and reader components. It does not claim production deployment.

## Install from this repository

Clone and check out the `openai` branch, then register the checkout with Codex:

```sh
git clone --branch openai https://github.com/Jiusi-pys/agent-plugins.git
codex plugin marketplace add ./agent-plugins
```

Select the desired plugin from the `jiusi-agent-plugins` marketplace in Codex. The imported personal plugins are now included in this repository; no reference to the original user's local directories is required.

The `openai` branch is the published Codex catalog. To try changes that are still on a feature branch, check out that branch before registering the local repository. For book-translator 0.2.1 on `codex/book-translator`:

```sh
git clone --branch codex/book-translator https://github.com/Jiusi-pys/agent-plugins.git agent-plugins-book-translator
codex plugin marketplace add ./agent-plugins-book-translator
```

A push to a feature branch does not update the `openai` catalog. See the [dependency and installation guide](plugins/book-translator/skills/book-translate/references/dependencies.md) for selecting the actual enabled EPUB editor.

## Book translation and Classical Chinese modernization

`book-translator` 0.2.1 offers two workflows, with beginner-friendly explanations and clearly marked hypothetical examples where useful:

| Input | Output | Workflow |
| --- | --- | --- |
| Foreign-language EPUB | Simplified Chinese EPUB | Verify common title/author translations online, translate chapters in parallel, then perform independent chapter and full-book review |
| Classical Chinese text, UTF-8 TXT, or Markdown | Modern Chinese Markdown with original text and detailed notes | Live primary-source research, independent candidate translations, selection based on evidence, and independent review |
| Classical Chinese EPUB | Modern Chinese EPUB with linked original text and detailed notes | The same research and review process, followed by the existing EPUB editor |

Classical Chinese translation starts with the user's actual text. No rehearsal, sample book, or prepared research dossier is required:

1. Two independent research agents per chapter locate and read the relevant original works, ancient commentaries, and alternative interpretations. They investigate wording, punctuation, allusions, historical institutions, and textual variants, recording editions, locations, quotations, and actual reading traces.
2. Two separate translators independently produce complete drafts and annotations. The assigned lead translator compares them passage by passage, selects or revises wording based on the sources, and records significant choices.
3. A dedicated chapter reviewer and a new full-book reviewer independently compare the original, translation, notes, sources, and task records. New questions return to research and revision until substantive issues are resolved or a concrete evidence/access gap is reported.

Quality determines the depth of research and revision. Classical Chinese jobs have no fixed three-round revision limit and do not reduce source checking, annotation detail, or full-text review to save time or cost. Host concurrency and access limits still apply; jobs can queue work and preserve progress for resumption. Supported alternative readings remain visible in the notes.

The plugin contains its own `translation-review` skill and does not modify or depend on `agentic-review`. Text-only Classical Chinese jobs do not require EPUB editor. EPUB workflows resolve the currently enabled `epub-editor` plugin and validate its real CLI before use.

Provide the input text or file path with a request such as:

> 将这份古文精译为现代汉语，实时派出 sub-agent 查阅对应原典和古注，详细解释《诗经》《春秋》等用典，保留原文对照、异说与出处，双稿择优并独立全文复核。质量优先，不因时间和花费减少查证。

Source snapshots and version checks make the work traceable; they do not prove that an agent actually read a source or that an interpretation is infallible. The workflow therefore also requires real research calls and independent source review. Digital-text verification and facsimile collation are reported separately.

See the [plugin README](plugins/book-translator/README.md), [Classical Chinese skill](plugins/book-translator/skills/classical-translate/SKILL.md), and [live research and selection workflow](plugins/book-translator/skills/classical-translate/references/live-research.md) for the full contract.

## Video-link speech extraction

`video-text-extract` 0.1.0 runs cat-catch → FFmpeg → Whisper large-v3 → local Qwen 27B → one independent `gpt-6-luna / max` reviewer. It preserves meaning, numbers, negation and uncertainty while fixing recognition errors and removing obvious fillers/repetition. The final UTF-8 TXT uses the video title; intermediate media, drafts and logs are deleted, with brief error records retained for failed jobs.

This workflow requires Windows, the validated RX 7900 XTX / Vulkan0 runtime, existing native tools and model files, and Codex sub-agent support. Tool and private output directories are configurable; no personal paths, weights, account state or test video are packaged. Automatic title retrieval can fail on restricted pages and must be reported; a verified title can be supplied explicitly. See the [setup, cleanup contract and actual validation limits](plugins/video-text-extract/README.md).

## Fenbi course materials and exercise history

`fenbi-exporter` 0.1.0 uses Python and Playwright to save accessible course handouts and teaching-assistant notes in their original formats, and export Xingce/Shenlun exercise history as Markdown, JSON, and local images. Uncertainty marks and favorites are separate three-state fields; unknown values and incomplete records remain visible in the result. Runs support date or record-link filters, progress recovery, content reuse, and version snapshots.

Install `fenbi-exporter@jiusi-agent-plugins` from the registered repository marketplace. On first use, sign in manually in the dedicated Chromium window; later runs reuse the private local profile. Exports default to `Documents/FenbiExports`. Windows download crashes can be retried with `--fresh-session`, which reuses login state in memory. Videos, automatic answering, and changes to online records are outside its scope.

The [plugin guide](plugins/fenbi-exporter/README.md) covers setup, natural-language use, CLI commands, output layout, and validation limits. Local validation includes 34 automated tests and actual lecture/assistant-note downloads; the separate CI workflow runs account-free tests on Windows and Linux. Browser profiles, signed links, and downloaded user materials are not packaged.

## Repository regression status (2026-10-11)

The current plugin source was tested on US Ubuntu: **279 passed, 8 skipped, 0 failed/error (287 discovered)** across all five test directories. The 8 opt-in Calibre/Pandoc integration tests were skipped because those engines are unavailable on the disk-constrained server; all 8 passed on Windows with the actual engines, including all 90 conversion directions. WeRead's 19 regressions passed on US. See the [full results, exact skip list, source hashes and validation limits](docs/reviews/2026-10-11-plugin-us-full-suite.md).

The separate Jiusi reader repository's four failures were subsequently reproduced and fixed in `b134b73`; its expanded US suite passed all 55 tests. See the [reader fix and validation record](docs/reviews/2026-10-11-reader-us-fixes.md). That backend commit was pushed to the reader's development branch; the EPUB frontend adaptation remains local. Neither push deploys the reader or reloads installed plugin caches.

## Repo-local Codex surfaces

- `/.agents/plugins/marketplace.json`

## Notes

- `agentic-review` includes a Python inventory helper and review reference documents.
- `epub-editor` 0.2.2 requires Python with the dependencies in its `requirements.txt`; conversion uses local Calibre for inputs other than EPUB/Markdown and for TXT/MOBI/AZW3/DOCX/FB2 export, and Pandoc for Markdown input and HTML/Markdown/ODT/RTF export. Markdown to EPUB requires only Pandoc; Markdown to AZW3 requires both engines. Its EPUB editing CLI remains available with standard/preserve layout modes; pure conversion does not automatically apply layout. See its README for setup, format differences, and tests.
- Both plugins preserve their local skill instructions and supporting files while exposing the same interface metadata through the standard and Codex manifests.
- `weread-exporter` requires Python, Playwright, and a locally installed Chromium browser. It only exports books the user is authorized to read.
- `book-translator` requires real sub-agent tools, web search, local file access, and Python 3.11+ with its declared dependencies. EPUB workflows additionally require the enabled `epub-editor` plugin; text-only Classical Chinese jobs do not. Work directories retain source evidence, candidate drafts, selection records, and reviews without overwriting the original input.
- `plugins/multi-review` and `.claude-plugin/marketplace.json` are retained Claude-oriented content from the merged local history. They are not entries in the Codex catalog; the legacy Claude catalog is not the installation source for this branch.
