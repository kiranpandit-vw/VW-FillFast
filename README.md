# VW_FillFast

**SAP material processing for Windows · v48 · Kiran Pandit**

Run a selected set of SAP transactions for each material in a CSV. The control panel shows the active step, a live SAP preview, successful and failed counts, and average time per successful material. Confirmed steps are recorded in the same CSV so a later run can pick up unfinished work.

[Gallery](#screenshots) · [Install](#installation) · [CSV layout](#csv-layout) · [Run a batch](#run-a-batch) · [Recovery](#recovery) · [Troubleshooting](#troubleshooting)

> [!IMPORTANT]
> **Supported Language SAP - English**  
> Sign in with language `EN`. The supplied session matcher expects `L1P(n)/200`. Verify the system, client and session before pressing **Start batch**. This is desktop automation with real SAP saves and changes to user defaults. There is no dry run or automatic rollback. Start with one authorized test material.

## Screenshots

[1](#screen-1) · [2](#screen-2) · [3](#screen-3) · [4](#screen-4)

Choose a number to jump to a screen. Click an image to open it at full size.

### Screen 1

[![VW_FillFast control panel screenshot 1 of 4](Snapshot/gui1.png)](Snapshot/gui1.png)

[← Previous](#screen-4)  ·  **1 / 4**  ·  [Next →](#screen-2)  ·  [Gallery](#screenshots)

### Screen 2

[![VW_FillFast control panel screenshot 2 of 4](Snapshot/gui2.png)](Snapshot/gui2.png)

[← Previous](#screen-1)  ·  **2 / 4**  ·  [Next →](#screen-3)  ·  [Gallery](#screenshots)

### Screen 3

[![VW_FillFast control panel screenshot 3 of 4](Snapshot/gui3.png)](Snapshot/gui3.png)

[← Previous](#screen-2)  ·  **3 / 4**  ·  [Next →](#screen-4)  ·  [Gallery](#screenshots)

### Screen 4

[![VW_FillFast control panel screenshot 4 of 4](Snapshot/gui4.png)](Snapshot/gui4.png)

[← Previous](#screen-3)  ·  **4 / 4**  ·  [Next →](#screen-1)  ·  [Gallery](#screenshots)

<!-- Add redacted PNG images under Snapshot/ with the exact lowercase filenames above. Keep paths relative to README.md. -->

## Installation

Use a Windows desktop with SAP GUI, Python 3.11 with Tkinter, and Tesseract OCR with English language data. The [installation guide](INSTALL_GUIDE.txt) covers installation, language selection and verification. Keep the three Python files together. The helper filename is spelled `defult.py`.

Open CMD or PowerShell in the project folder and run these commands.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe vw_fillfast.py
```

For subsequent launches, use the last command. The Python dependencies are listed in [requirements.txt](requirements.txt). Tesseract is a separate desktop installation. The worker checks the Tesseract-OCR folders under Program Files and the user's local Programs directory, then tries the executable on PATH.

## Transaction sequence

| Order | T-code | Operation | CSV result |
| --- | --- | --- | --- |
| 1 | MM01 | Start a fresh create transaction, copy from H, fill basic data, classification and MRP 1 | M |
| 2 | MMSC | Extend the material to the configured storage locations at the selected plant | N |
| 3 | CS01 | Create the material BOM with usage `Z`, verifying material and plant on the overview | O |
| 4 | CA01 | Copy a routing using the routing reference in SAP settings | P |
| 5 | MM02 | Open MRP 4, create and check production version `E001` | Q |

The initial selection includes MM01, MMSC and CS01. Saved preferences can change it. Only enable CA01 and MM02 when their prerequisites are in place. **Select all T-codes** enables the complete sequence.

### Defaults during the batch

The first MM01 and first MM02 reached in each run check and save their view and plant defaults within the transaction. The eight views are Basic Data 1, Basic Data 2, Classification, MRP 1 through MRP 4, and Advanced Planning. No separate setup run is needed.

| Setting | Shipped value |
| --- | --- |
| Industry and type | Mechanical engineering · Unvalued Material |
| Plant and MRP status | `1****` · `50` |
| CA01 reference and overall status | `3G********` · `4` |
| Screen timeout | 30 seconds |
| MMSC locations per page | Up to 10 |
| MM02 version and description | `E00*` · `************ LB` |
| MM02 validity | Workstation date through `31.12.9999` |
| MM02 alternative BOM and usage | `1` · `Z` |

Default storage locations are `D0**`, `F***`, `F28*`, `F3*1`, `F3**`, `S2**`, `S3*1`, `W**1`, `X**1`, `X**7`, `X***`, `X***`, `X***` and `F***`. Verify them for the destination plant. The CA01 reference must differ from the target material.

## CSV layout

Copy [materialdata_sample.csv](materialdata_sample.csv) to `materialdata.csv` and replace the fictional row with approved data. Use comma-delimited UTF-8. Keep row 1 for headings and row 2 as a spacer. Material records begin at row 3. Preserve empty columns, leading zeros and embedded spaces in identifiers.

| Column | Meaning | Operator guidance |
| --- | --- | --- |
| A | Material | Target identifier. Blank rows are skipped. |
| B | Description | MM01 basic data |
| C / D | Gross / net weight | Numbers without thousands separators |
| E | Weight unit | Use the SAP unit for the material |
| F / G | Source metadata | Preserved, for example date and source status |
| H | Reference material | Required when MM01 is pending |
| I / J | Classification | Level 4 in I, Level 3 in J |
| K | MRP controller | Preserve the exact code |
| L | Status and notes | Current outcome, save checkpoints and audit notes |
| M / N / O / P / Q | Transaction results | MM01, MMSC, CS01, CA01 and MM02 respectively |
| R | Actual Condition | Done, Suspected or blank |
| S | Time taken | Latest recorded attempt in `HH:MM:SS` |

**Back up the entire file before starting.** The application writes directly to the selected CSV. Startup prepares R and S and formats weights across the file before selecting rows. Keep R and S available for these results. Valid integers stay unchanged. Decimal inputs are rounded half up to three places using a comma. For example, `483` stays `483`, while `483.1` and `483,1` become `483,100`. Quote decimal-comma values in raw CSV, as in `"155,400"`.

## Run a batch

1. Close Excel and finish unrelated SAP work. Sign in manually and leave SAP visible on an unlocked desktop.
2. On **Overview**, choose the session and CSV. Check the plant, references, locations and selected transactions under **SAP settings** and **Overview**.
3. Set **From** and **To** for an inclusive range. A To value of `0` includes the remaining records. For one test material, select exactly one row under **Materials** and click **Use selected rows**.
4. Confirm the row count and T-codes. **Stop after first success** can visit several failed rows before stopping. **Skip rows with a comment in L** can exclude failed rows that you meant to retry.
5. Click **Start batch**. Leave the mouse, keyboard and clipboard available to the automation. Watch the live preview or the floating controls.
6. Inspect the results in SAP and the CSV before increasing the batch size. See the [operator runbook](working.txt) for the step-by-step recovery procedure.

### Controls and timing

| Control | Action |
| --- | --- |
| Materials | Search, filter by condition or column, and scroll in both directions |
| Select visible → Use selected rows | Apply a filtered list to the batch. Filtering alone changes only the display. |
| Click a material number | Copy the identifier when idle |
| Double-click a cell → Save CSV | Edit an eligible cell while idle. Column S is automatic. Reload discards the displayed copy and reads the file again. |
| Ctrl+Alt+P / Ctrl+Alt+S | Pause or resume / request stop at a safe checkpoint |
| Screenshot / Logs folder | Capture the current screen / open local diagnostics |
| Activity log / Errors | Search or export logs and inspect failed rows |

**Average per material** uses successfully completed rows in the current batch. For example, two successes taking one minute and two minutes produce `00:01:30`, even if a third row fails. Pauses are excluded. S may also show a failed or stopped attempt. Rerunning only MM02 records the new MM02 attempt time, so compare averages across similar selections.

## Recovery

- **Done in R** means the selected work succeeded. **Completed in L** tracks the full sequence. Check M through Q to see which steps have records.
- **Suspected** indicates a row that needs review. A recovered yellow warning, delayed Classification screen or status-bar OCR identifier mismatch alone does not invalidate a completed transaction.
- **Review save** means the outcome needs confirmation. Keep the CSV and logs intact. Check SAP before repeating a save. Some interrupted steps have dedicated recovery checks. A stop cannot reverse committed changes.
- **Continue to next material** skips the remaining steps for a failed material when recovery is safe. Lost focus, uncertain input, an unresolved dialog or a file conflict can still stop the batch.
- To retry, correct the cause, reload the CSV, filter **Suspected**, select the intended records and click **Use selected rows**. Enable the remaining T-codes and check the scope again. Preserve confirmed steps.

### How screen verification works

The worker uses Windows focus checks, screenshots, image matching, clipboard reads and English OCR. It takes new screenshots and can reuse recent OCR for identical pixels within a step. A successful status message may be accepted even when OCR misreads an identifier. Review discrepancies in L against SAP. Pre-save checks still apply. A recognized classic Outlook reminder may close automatically during a batch.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| SAP session missing | Verify login, English language, session title and client. Choose the correct session if several are open. |
| No pending materials | Check the range, selected rows, T-codes, completed results and skip-comment option. |
| CSV locked or modified | Close other editors. Reconcile external edits before reloading. |
| CS01 overview delayed | Allow the title to settle. If verification fails, check the active window, material, plant and screenshot before retrying. |
| MM02 reports no BOM | Check CS01, plant, usage, alternative and validity in SAP. |
| Net weight exceeds gross weight | Verify C, D and E. Acknowledging the SAP warning does not correct the data. |
| OCR misses fields | Verify English OCR data, display scale, SAP theme and visible layout. Remove overlapping windows. |

## Project files

| File | Purpose |
| --- | --- |
| [vw_fillfast.py](vw_fillfast.py) | Control panel, Materials table, progress, hotkeys and floating controls |
| [main.py](main.py) | SAP navigation, OCR, validation, timing, CSV writes and recovery |
| [defult.py](defult.py) | View selection and organizational defaults |
| [requirements.txt](requirements.txt) | Direct Python dependencies |
| [INSTALL_GUIDE.txt](INSTALL_GUIDE.txt) | Workstation setup and first launch |
| [working.txt](working.txt) | Daily operating procedure |

Keep real CSVs, `control_panel_settings.json`, `.venv/`, `logs/` and unredacted screenshots out of source control. For the gallery, place four redacted PNG files in `Snapshot/` as `gui1.png`, `gui2.png`, `gui3.png` and `gui4.png`. Match capitalization exactly. The gallery uses relative links and section anchors, so moving between screenshots needs no script.
