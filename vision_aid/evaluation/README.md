# Automated Model Evaluation

`visionaid-evaluate` benchmarks LLM models for va-dat accessibility auditing against a human audit on frozen HTML snapshots, outputting a single self-contained HTML report focused on **price-to-performance**.

## How It Works

`visionaid-evaluate` automates benchmarking a model end to end in four steps:

1. **Freeze the pages once (`capture`).** Downloads every URL in the human audit's `URL list` tab to local HTML snapshots so every model and repeat run is evaluated on identical HTML.
2. **Run va-dat in memory.** For each page, runs va-dat's deterministic programmatic checks and its LLM audit pipeline (extractors, Pass 1 filters, prompt templates, and normalizers) using the model under test. Optionally repeats `-n` times to measure variance, all under a shared `--max-cost-usd` cap.
3. **Match tool findings to human findings with a matcher model.** A separate structured-output matcher model (default `gpt-6-luna`) compares va-dat's findings against each human finding on the page. It counts a match only when both the element and the underlying accessibility issue line up, and each tool finding can match at most one human finding. Programmatic matches are cached per URL so they are only graded once across models and runs.
4. **Render a single portable `report.html`.** Writes one self-contained HTML report showing catch rates, token/cost breakdown by role, and an expandable audit trail with the matcher's written reason for every human finding so decisions can be spot-checked directly.

## Prerequisites

1. Install dependencies with `uv sync`.
2. Configure provider API keys in `.env` (or your environment) for both the model under test and the matcher model:
    - `ANTHROPIC_API_KEY` for Anthropic models (`claude-*`)
    - `OPENAI_API_KEY` for OpenAI models (`gpt-*`)
3. Place the human audit Excel file at the repository root (`Pristine Accessibility Defect Report.xlsx`), or pass a custom path via `--human-audit`. See [Human Audit Excel Format](#human-audit-excel-format) and the ready-to-edit template at [`human_audit_template.xlsx`](human_audit_template.xlsx).

## Human Audit Excel Format

The evaluator reads two tabs (exact tab names, case-sensitive) from the `.xlsx` file. Start from [`human_audit_template.xlsx`](human_audit_template.xlsx) or adapt an existing Vision Aid defect report to match:

### 1. `URL list` tab

- Must have a **`URL`** column in row 1 (other columns such as `#`, `Web page name`, and `Status` are optional).
- Every non-blank entry in `URL` must be unique; at least one URL is required.

### 2. `Defect report` tab

- Row 1 must contain these **8 required column headers** (exact spelling and case, in any column order):
  - `element name`
  - `Page name`
  - `Issue Title`
  - `Steps to Reproduce`
  - `actual result`
  - `expected result`
  - `Recommendation for Fix`
  - `WCAG Sc`
- Extra columns (such as `Sr. #`, `Browser Combination`, `Impact`, or `Comment`) are allowed and passed through as additional context for the matcher.
- **Row rules:**
  - `Issue Title` must be non-empty on every non-blank row.
  - Set `Page name` to `Global` (case-insensitive) for site-wide findings that should be evaluated on every URL in `URL list`.
  - For all other rows, `Steps to Reproduce` must contain a URL matching **exactly one** URL in `URL list` (if an exact match fails, any `#fragment` on the URL is stripped before matching).
  - `WCAG Sc` may contain one or more WCAG numbers (e.g., `1.3.1` or `1.3.1, 3.3.2`) or be left blank.

## Two-Command Workflow

### 1. Capture frozen HTML snapshots

Download every URL listed in the human audit's `URL list` tab into a new snapshot folder (`snapshots.json` + `page-NNN.html` files) so every model is evaluated against identical HTML (`--output-dir` itself must not already exist; parent directories are created automatically if needed):

```bash
uv run visionaid-evaluate capture \
  --human-audit path/to/human-audit.xlsx \
  --output-dir .model-evaluation/snapshots
```

### 2. Run automated evaluation

Evaluate a model against the captured snapshots:

```bash
uv run visionaid-evaluate run \
  --human-audit path/to/human-audit.xlsx \
  --snapshots .model-evaluation/snapshots \
  --model claude-haiku-5-5 \
  --max-cost-usd 2.00
```

### Common variations

- **Inline capture shortcut** — capture fresh snapshots and run immediately in one command (`--output-dir` must not already exist):
    ```bash
    uv run visionaid-evaluate run \
      --human-audit path/to/human-audit.xlsx \
      --capture \
      --output-dir .model-evaluation/snapshots-fresh \
      --model claude-sonnet-5-5 \
      --max-cost-usd 5.00
    ```
- **Subset / smoke testing (`--url`)** — restrict evaluation to one or more listed URLs (repeatable; unknown URLs fail before any API calls):
    ```bash
    uv run visionaid-evaluate run \
      --human-audit path/to/human-audit.xlsx \
      --snapshots .model-evaluation/snapshots \
      --url https://example.org/ \
      --url https://example.org/contact \
      --max-cost-usd 1.00
    ```
- **Multi-run series (`-n` / `--runs`)** — run the model under test `N` times against the same snapshots to measure variance (mean, min, max, sample standard deviation, and per-finding `k/N` catch frequency):
    ```bash
    uv run visionaid-evaluate run \
      --human-audit path/to/human-audit.xlsx \
      --snapshots .model-evaluation/snapshots \
      --model claude-haiku-5-5 \
      -n 3 \
      --max-cost-usd 5.00 \
      --yes
    ```

## CLI Reference

### `visionaid-evaluate capture`

| Flag            | Default                                     | Description                                                                  |
| --------------- | ------------------------------------------- | ---------------------------------------------------------------------------- |
| `--output-dir`  | (required)                                  | Directory where `page-NNN.html` files and `snapshots.json` are written (must not already exist; parent directories are created automatically) |
| `--human-audit` | `Pristine Accessibility Defect Report.xlsx` | Path to the human audit Excel file                                           |

### `visionaid-evaluate run`

| Flag                      | Default                                     | Description                                                                                      |
| ------------------------- | ------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `--snapshots`             | —                                           | Path to a snapshots directory or `snapshots.json` manifest (mutually exclusive with `--capture`) |
| `--capture`               | off                                         | Capture fresh HTML snapshots before running evaluation (requires `--output-dir`)                 |
| `--output-dir`            | —                                           | Snapshot directory to create (must not already exist; required with `--capture`, disallowed with `--snapshots`) |
| `--human-audit`           | `Pristine Accessibility Defect Report.xlsx` | Path to the human audit Excel file                                                               |
| `--model`                 | `claude-haiku-5-5`                          | Model under test (from shared presets in `processing_scripts/llm_client/presets.py`)             |
| `--matcher-model`         | `gpt-6-luna`                                | Unified matcher model used for both programmatic and LLM matching                                |
| `-n`, `--runs`            | `1`                                         | Number of evaluation runs (`>= 1`)                                                               |
| `--url`                   | all snapshot URLs                           | Restrict evaluation to a listed URL (repeatable)                                                 |
| `--max-cost-usd`          | (required)                                  | Positive USD cost guardrail shared across all roles                                              |
| `--yes`, `--approve-live` | off                                         | Skip the interactive pre-spend confirmation prompt                                               |

Available model presets: `claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5`, `gpt-6-luna`, `gpt-6.1-sol`.

## Programmatic Match Cache (`programmatic-matches.json`)

Programmatic accessibility checks are deterministic on frozen HTML snapshots. Rather than re-matching them on every evaluation, `run` maintains a lazy per-URL cache at `<snapshots-dir>/programmatic-matches.json`:

- For each evaluated URL, `run` reuses the cached decisions if present.
- For any URL not yet cached, `run` executes va-dat's programmatic checks, matches them against the human findings using `--matcher-model`, and persists the updated cache immediately after each URL.
- Subsequent runs (including across different `--model` values) reuse cached URLs at zero programmatic-matcher cost.
- To rebuild cached programmatic matches, delete `programmatic-matches.json` (or remove individual URL entries from it).

## Budget Guardrail & Failure Handling

- Before making any API calls, `run` prints an **Evaluation Plan** (model under test, matcher model, run count, page count, pricing schedule, and `--max-cost-usd` guardrail) and prompts you to type `yes` unless `--yes` / `--approve-live` is passed.
- One `--max-cost-usd` limit covers all three roles (`Programmatic Matcher`, `Model Under Test`, and `LLM Matcher`), tracked from provider-reported token usage against the bundled `pricing.json` schedule and checked before each request.
- Within a multi-run series, if a single run fails (request error, unparseable response, or matcher validation failure after one automatic retry), that run is recorded as `Incomplete` with its reason and the series continues to the next run.
- If `--max-cost-usd` is reached, the series stops early, still writes `report.html` covering completed runs, and exits with status `1` whenever fewer than `-n` runs complete.

## Scoring Definitions

All human findings on each evaluated page are passed to the unified LLM matcher so granular results show full LLM behavior, including overlap with programmatic checks.

- **Programmatic rate:** `programmatic catches / total human findings` (constant across runs on fixed snapshots).
- **LLM rate (headline performance metric):** `LLM catches on non-programmatic findings / non-programmatic human findings`. Any human finding not matched programmatically is expected to be caught by the LLM; programmatically caught findings are excluded from the headline LLM rate so the model under test is not penalized for checks its prompts are not asked to perform.
- **Overall rate:** `findings caught by either source (programmatic or LLM) / total human findings`.
- **`Global` findings:** Findings scoped as `Global` in the human audit are evaluated on every evaluated page, counted **once per run**, and marked caught by a source if that source catches the finding on **any** evaluated page.
- **Multi-run series (`-n > 1`):** Reports mean, min, max, and sample standard deviation for LLM and Overall rates over completed runs, plus per-finding catch frequency (`k/N`).

> **Note on parity with va-dat tool:** The evaluator runs va-dat's extractors, Pass 1 filters, prompt templates, and normalizers in memory, but skips va-dat's false-positive filter and LLM deduplication. As a result, evaluated LLM findings differ from the main tool's post-processed CSV output.

## Output (`report.html`)

All intermediate prompts, payloads, raw LLM responses, normalized findings, and match decisions remain in memory. Each `run` writes a single self-contained, portable HTML report under the git-ignored `.model-evaluation/` directory:

```text
.model-evaluation/YYYYMMDD-HHMMSS-<model>/report.html
```

The report opens with **LLM Catch Rate** and **LLM Cost / Run** headline cards for quick price-to-performance comparison, followed by Detection Rates, Cost Breakdown by Role, Runs Summary, and an expandable Granular Findings table with per-finding match IDs, match reasons, and review notes (plus print support).
