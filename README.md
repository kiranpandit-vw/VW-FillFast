# VW_FillFast

**Windows desktop automation for SAP material processing** · Built by Kiran Pandit

# ⚠️ Important Note
**Ensure that the SAP GUI language is set to English before running the automation script.**

VW_FillFast reads materials from a CSV file and works through the selected SAP transactions for **one material at a time**. The control panel shows the active material, current step, elapsed time and live SAP screen. After each confirmed save, it records progress in the same CSV so you can resume unfinished work.

[Installation](#installation) · [First-run setup](#first-run-setup) · [CSV format](#csv-format) · [Running a batch](#running-a-batch) · [Recovery](#recovery) · [Troubleshooting](#troubleshooting) · [Development](#development)

> [!WARNING]
> **Start with one authorized test material in a test system.** The application sends real keyboard and mouse input to SAP. Setup changes user defaults, and a batch can commit material changes. There is no dry-run mode or automatic rollback across transactions.

## Workflow

| Order | Transaction | Action | Completion column |
| --- | --- | --- | --- |
| 1 | MM01 | Create the material using a reference, basic data, classification and MRP values | M |
| 2 | MMSC | Extend the material to the configured storage locations | N |
| 3 | CS01 | Create a material bill of material (BOM) with usage `Z` | O |
| 4 | CA01 | Copy a routing from a separate reference material | P |
| 5 | MM02 | Create and check production version `E001` on MRP 4 | Q |

```mermaid
flowchart TD
    A[Select SAP session and CSV range] --> B[Read next eligible material]
    B --> C[Run next selected unfinished transaction]
    C --> D{Save confirmed?}
    D -->|Yes| E[Update CSV comment and step marker]
    E --> F{More steps for this material?}
    F -->|Yes| C
    F -->|No| G{Continue batch?}
    D -->|Error or uncertain result| H[Record failure and capture screen]
    H --> I{Continuation enabled and safe?}
    I -->|Yes| G
    I -->|No| J[Stop for review]
    G -->|Yes| B
    G -->|No| K[Show run summary]
```

If rows 4 and 5 both need all five transactions, the application completes MM01 through MM02 for row 4 before starting MM01 for row 5. If a step fails, the remaining steps for that material are skipped. Earlier SAP saves remain in effect.

## Feature inventory

| Area | Implemented capabilities |
| --- | --- |
| Overview | SAP connection selector, Online/Offline window detection, CSV Browse/Open/Reload, transaction selection, inclusive row range, progress/completed/failed/remaining counters, elapsed time, current step and live capture |
| Materials | Scrollable queue, material attributes, color-coded comment/status, individual M–Q markers, selected-row range and reload |
| Activity log | Level filter (ALL/DEBUG/INFO/WARNING/ERROR), text search, auto-scroll, clear view, export and log folder access |
| SAP settings | Editable industry, material type, shared plant, MRP status, routing reference, CA01 Overall Status via Edit, classification navigation, timeout, locations per page, storage location list and capture option; persistent settings |
| Errors | Latest-batch row/material/transaction/message, screenshot opening and failed-row selection |
| Run controls | Background worker, floating topmost controls, global pause/resume and stop shortcuts, checkpoint-based cancellation, PyAutoGUI fail-safe, preview enlargement when idle or paused |
| Recognition | Local Tesseract OCR, OpenCV geometry and embedded image templates, clipboard readback and exact OCR checks for critical identifiers, screen and foreground checks |
| Persistence | Per-transaction save checkpoints, completion markers, legacy comment support, atomic CSV replacement, external modification detection and local settings |

The default selected steps are MM01, MMSC and CS01; CA01 and MM02 are initially off. Saved preferences can override these defaults. The GUI detects an existing SAP window, not server connectivity or authorization. No SAP credentials are requested by the tool. It does not use a cloud OCR API or SAP GUI scripting interface in the supplied implementation.

## Installation

### Requirements

- Windows with an interactive desktop, Python 3.10 or later with Tkinter, and SAP GUI for Windows.
- An authorized SAP session already signed in to the intended system and client.
- English SAP screen labels and a layout compatible with the bundled screen templates.
- Tesseract OCR with English language data (`eng`).
- A writable application folder and a writable local CSV file.

The automation uses screen images, optical character recognition (OCR), the Windows clipboard, keyboard shortcuts and mouse clicks. Keep the desktop unlocked and SAP visible. A dedicated SAP session on the primary display is recommended. Avoid changing display scaling, theme or monitor placement during a run.

### Project files

Keep these files together in the repository root.

| File | Purpose |
| --- | --- |
| [vw_fillfast.py](vw_fillfast.py) | Launches the Tkinter control panel, live preview, run controls and error viewer |
| [main.py](main.py) | Handles session detection, CSV processing, screen matching, SAP transactions and save checks |
| [defult.py](defult.py) | Configures and verifies the default SAP material views for MM01 and MM02 |
| `README.md` | Installation and operator guide |
| [working.txt](working.txt) | Detailed execution and recovery walkthrough |
| [requirements.txt](requirements.txt) | Python dependencies |
| [requiremnt.txt](requiremnt.txt) | Compatibility copy using the requested filename |
| [materialdata.csv](materialdata.csv) | Original supplied CSV, unchanged; review before use |

Rename the uploaded `vw_fillfast(1).py` to `vw_fillfast.py` and `materialdata(1).csv` to `materialdata.csv` when placing them in the project folder. Keep the spelling **`defult.py`**. The control panel imports that exact module name.

### Install Python dependencies

Open PowerShell in the project folder. The commands below use Python 3.11 as an example and run the virtual environment directly.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tkinter
```

Close the Tkinter demonstration window after it opens. If it fails to open, install the Tcl/Tk component of your Python distribution.

### Configure OCR

Install the Tesseract executable separately through your approved software source. The Python package `pytesseract` provides the interface to the OCR engine. The application checks these locations and can also use an executable available on `PATH`.

- `C:\Program Files\Tesseract-OCR\tesseract.exe`
- `%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe`

For a standard machine-wide installation, verify that the output includes `eng`.

```powershell
& "C:\Program Files\Tesseract-OCR\tesseract.exe" --list-langs
```

### Launch VW_FillFast

```powershell
.\.venv\Scripts\python.exe vw_fillfast.py
```

In **Overview**, select the intended SAP connection. **Online** means a matching SAP window was detected. Confirm the system, client, user and authorizations before starting. The window filter is defined by `SAP_TITLE` in `main.py` and targets a specific SAP environment. Review it before deployment to another system.

## First-run setup

**SAP Check and Setup** appears above MM01. Click the setup label for the one-time setup notice. Use **Run setup** to perform the configuration. The batch action becomes available after verification succeeds.

1. Open a dedicated SAP session with no unsaved work.
2. Select the session in Overview and choose **Run setup**.
3. Supply an eligible new MM01 material, a different existing **Copy From** material and an existing material that can be opened in MM02. A batch CSV is optional for setup.
4. Choose **Save default views** and leave SAP in the foreground.
5. Wait while the application sets the views, reopens the selection dialogs and verifies both transactions. Start the batch separately when ready.

For MM01, setup uses **Mechanical engineering** and **Unvalued Material**. In both transactions it uses **Default Setting** in the Select View(s) dialog. This saves the view selection without creating a material or updating the batch CSV.

| Selected views | Excluded visible views |
| --- | --- |
| Basic Data 1, Basic Data 2, Classification | Extended SPP Basic Data |
| MRP 1, MRP 2, MRP 3, MRP 4 | Extended SPP, Plant Stock |
| Advanced Planning | WM Execution, WM Packaging |

The setup routine expects the supported view list and highlighted selections. Stop and review the layout if your SAP role presents a different list.

After verification, the setup control is dimmed and unchecked. The local completion record is stored at `%LOCALAPPDATA%\VW_FillFast\sap_defaults.json`. It is separate from the application preferences. The record does not identify the signed-in SAP username. If you switch SAP users on the same Windows profile, verify the defaults again. To repeat setup, close the application, back up and rename the local completion record, then relaunch.

## CSV format

The default input is `materialdata.csv` beside the scripts. Use **Browse** to select another file. Save it as a comma-delimited UTF-8 CSV. The reader accepts a UTF-8 byte order mark.

**Rows 1 and 2 are reserved.** The supplied CSV uses row 1 for headers and row 2 as a blank spacer. Preserve this layout. A quoted header contains an embedded newline; it is still one logical CSV record. Material data begins on row 3. The program reads fixed column positions, so keep the unused columns in place. Rows with an empty material number are skipped.

| Column | Field | Guidance |
| --- | --- | --- |
| A | Material | Target material number. Preserve leading zeros and letters. |
| B | Description | MM01 Basic Data 1 description |
| C | Gross weight | Use the number format accepted by your SAP session |
| D | Net weight | Use the same weight unit as gross weight |
| E | Weight unit | SAP unit code, for example `G` |
| F | Date | Source metadata; not used for transaction input |
| G | Status | Source readiness metadata; not a batch eligibility filter |
| H | Copy From material | Reference required when MM01 is pending |
| I | Classification level 4 | Level 4 value |
| J | Classification level 3 | Level 3 value |
| K | MRP controller | Plant-specific controller code |
| L | Comment | Latest outcome, error or pending save review |
| M | MM01 | `MM01 done` |
| N | MMSC | `MMSC done` |
| O | CS01 | `CS01 done` |
| P | CA01 | `CA01 done` |
| Q | MM02 | `MM02 done` |

### Exact supplied CSV layout and sample

The included [materialdata.csv](materialdata.csv) is a byte-for-byte copy of your attachment. It contains three material records with existing results. The following clean fictional row uses the same header and spacer format; replace the example identifiers with authorized data.

```csv
"AIF Extracted Material numbers 
(required Master Data)",Material Description,Gross Weight,Net Weight,Unit of Weight,Date,Status,Reference material number ,Material group (level 4),logistics group (level 3),MRP Controller,Status,MM01,MMSC,CS01,CA01,MM02
,,,,,,,,,,,,,,,,
DEMO0001,Sample bracket,701,700,G,20.03.2026,Ready for Master data creation,REF_DEMO,L_SONSTIGES,775,4YS,,,,,,
```

**Important findings in the attached CSV:**

- Logical row 3 contains `Error 200` in L and no completion markers.
- Logical rows 4 and 5 contain `CS01` in O, whereas the code requires `CS01 done`. The validator rejects unrelated values in M–P. Verify the BOM in SAP before correcting O; do not automatically mark it complete.
- Row 5 has unresolved save-review notes in L. Reconcile them with SAP before retrying. Existing markers are not independent proof of a successful save.
- Row 3 has quoted comma-containing weights. Preserve the CSV quoting and confirm SAP's expected decimal format.
- F and G are preserved as metadata. G does not control whether a row runs.

Back up the original file before processing. Close Excel and other editors during the run. VW_FillFast writes progress to the selected file and checks for external modifications. Keep identifiers as text when preparing data in a spreadsheet.

## Running a batch

1. In **Overview**, confirm the SAP connection and the CSV path.
2. In **Materials**, review the rows. Set **From** and **To** to the same row for the first test. Both endpoints are inclusive. A **To** value of `0` includes the rest of the file.
3. Select the required transactions. Confirm that any prerequisites for skipped transactions already exist in SAP.
4. Review **SAP settings**, especially the plant, reference materials, storage locations and routing status.
5. Choose the error policy and click **Start batch**. The application maximizes the selected SAP window and begins processing.
6. Compare the first result in SAP with columns L–Q before expanding the range.

**Use selected row range** sets the lowest and highest selected row numbers. Selecting rows 4 and 7 also includes rows 5 and 6 if eligible.

### Transaction settings

| Transaction | Configuration and checks |
| --- | --- |
| MM01 | Uses column H for the reference, J and I for classification, and K for the MRP controller. Review the industry, material type, shared plant and MRP status. The supplied plant and MRP status defaults are `1400` and `50`. |
| MMSC | Enter one storage location per line. The supplied 14-location workflow pastes 10 entries, pages down twice and enters the final four. The save check recognizes the SAP status message **Function carried out**. |
| CS01 | Uses BOM usage `Z` and saves from General Item Overview. This workflow does not populate a component list from the CSV. |
| CA01 | Uses **Copy from → Routing** with the separate CA01 reference in settings. It must differ from the target material. Use **Edit** to change Overall Status, initially `4`. Save occurs on Operation Overview. |
| MM02 | Opens **MRP 4 → Production Versions → New Details**. It checks the BOM report and the green check status before returning through Overview to MRP 4 for Save. |

### MM02 production version

| Field | Value |
| --- | --- |
| Production version | `E001` |
| Description | `Lackieren LB` |
| Valid from | Current computer date in `DD.MM.YYYY` format |
| Valid to | `31.12.9999` |
| Alternative BOM | `1` |
| BOM usage | `Z` |

These values belong to the implemented workflow. Check the workstation date and confirm that the material has the required BOM before starting. If `E001` already exists, inspect it in SAP before attempting another creation.

### Operator controls

| Control | Behavior |
| --- | --- |
| **Pause / Resume** or `Ctrl+Alt+P` | Pauses at a checkpoint. Hover over the paused preview to enlarge it. |
| **Stop** or `Ctrl+Alt+S` | Requests a stop at the next checkpoint and leaves SAP open for inspection. |
| **Continue to next material** | On a recoverable error, records the failure, skips the rest of that material and attempts the next eligible row. Disabled by default. |
| **Stop after first success** | Ends the batch after one material completes its selected work. Earlier failed attempts are possible when continuation is enabled. |
| **Skip rows with a comment in L** | Excludes every row with a comment, including error and partial-progress rows. |
| **Save all screen captures** | Enables additional diagnostic images. Error capture is attempted independently. |

The floating controls show elapsed time and the current step over SAP. Use the on-screen buttons if global shortcuts are already assigned to another application. Do not manually change screens or clipboard contents during automation.

## Recovery

### How progress is recorded

Before a save attempt, the application writes a checkpoint such as `Review save MM02 - awaiting SAP confirmation` in L. After it recognizes success, it writes the transaction marker and updates the comment. A marker records an earlier result and does not perform a fresh SAP lookup.

When **Skip rows with a comment in L** is off, completed transaction markers are still respected. Older files with blank M–Q can also use recognized sequential completion comments in L for MM01, MMSC or CS01. Review legacy files before running them.

### Retry a failed material

1. Open **Errors** and select the failure. Read the row, material, transaction and message. Use **Open screenshot** and compare it with the **Activity log**.
2. If a save may have reached SAP, verify the actual material, plant and transaction result in SAP before replaying the step.
3. If the change was saved, reconcile the corresponding done marker with the verified result. If it was definitely unsaved, leave that marker blank. Resolve only the matching review entry in L and retain unrelated review notes. Keep the batch stopped during manual CSV edits.
4. Reload the CSV. Choose **Use failed row** or set both row limits manually. Disable **Skip rows with a comment in L** for the retry.
5. Recheck the selected steps and start the single row. Confirm the result before resuming the wider batch.

For example, if CA01 fails after MM01, MMSC and CS01 succeed, keep M–O intact. Once the routing issue is resolved, select CA01 and MM02 for that row. The completed work does not need to be repeated.

> [!IMPORTANT]
> A timeout after Save is an **unknown result**. Never clear a review warning just to restart the batch. The application has limited recovery paths for a pending MM01 save dialog and a prior MMSC timeout. If the evidence is insufficient, verify the result in SAP.

Continuation can still stop when the CSV cannot be written, a screenshot cannot be saved, SAP cannot be returned to a safe state or a pre-run validation fails. Stop requests do not reverse earlier commits.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Overview shows Offline | Sign in to SAP GUI, check the session title against `SAP_TITLE`, then select the intended connection. |
| Run setup remains visible | Check both default view lists, the setup log and write access to the local profile. |
| OCR cannot start | Verify the executable location and English language data. Restart the app after changing `PATH`. |
| Material appears correct but OCR disagrees | Inspect the capture for scaling, dropdown suggestions, obscured fields or similar characters such as `G` and `0`. Keep exact material verification enabled. |
| A screen times out | Check for a modal dialog or SAP status-bar error first. Increase the default 30-second timeout only if the expected screen is loading slowly. |
| MM02 stops at Production Version Overview | Inspect the visible version, validity dates and BOM check result. Verify whether SAP already contains the version before retrying. |
| A row is skipped | Check the range, column A, selected transactions, L comment filter and M–Q completion markers. |
| CSV access fails | Close spreadsheet editors, check folder permissions and compare the file with the last backup before resuming. |

## Development

The GUI passes settings and run commands to the automation core. The core plans work by row, invokes the transaction handlers and emits events for the control panel. The setup module manages view defaults separately from batch progress.

Run a syntax check from PowerShell after editing the scripts.

```powershell
.\.venv\Scripts\python.exe -m py_compile vw_fillfast.py main.py defult.py
```

Compilation checks Python syntax only. For an end-to-end test, use an approved non-production SAP environment. Verify setup, a single material, a two-row run, pause and resume, a failed row under each error policy, and a restart with existing completion markers. Confirm the SAP records independently of the CSV.

### Local files and privacy

| Location | Contents |
| --- | --- |
| `control_panel_settings.json` | Local control panel preferences |
| `logs/sap_mm01_*.log` | Timestamped run logs |
| `logs/error_*.png`, `logs/screens/*.png` | Error screenshots and optional screen captures |
| `%LOCALAPPDATA%\VW_FillFast\sap_defaults.json` | Local setup verification record |
| Selected CSV | Material data, comments and completion markers |

Logs and screenshots can contain sensitive business data. Before publishing, review the scripts for environment-specific system names, references, storage locations and embedded screen templates. Check your organization's sharing rules. Keep local operational files out of version control.

Suggested `.gitignore` entries for this project follow.

```gitignore
.venv/
__pycache__/
*.py[cod]
*.csv
logs/
control_panel_settings.json
sap_defaults.json
```

Review already tracked files separately. Adding ignore rules does not remove files from Git history.

---

**VW_FillFast** · By Kiran Pandit
