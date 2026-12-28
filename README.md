<div align="center">

<img src="rowsetta/static/brand/wordmark.png" width="300" alt="Rowsetta">

<h3>Translate and label thousands of rows, fast and free.</h3>

<p>Open-source data translation and labeling for Windows.<br>Uses on-device Chrome and local AI, so your files stay on your PC.</p>

<p>
  <img src="https://img.shields.io/badge/Windows-10_%7C_11-a8492f" alt="Windows 10 and 11">
  <img src="https://img.shields.io/badge/Python-3.11+-a8492f?logo=python&logoColor=white" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/github/v/release/Galaxy-GunPowder/rowsetta?color=a8492f&label=release" alt="Latest release">
  <img src="https://img.shields.io/badge/license-MPL_2.0-a8492f" alt="MPL 2.0 license">
</p>

<p>
  <a href="https://github.com/Galaxy-GunPowder/rowsetta/releases/latest">Download</a> &nbsp;·&nbsp;
  <a href="https://rowsetta.lientertainment.site">Website</a> &nbsp;·&nbsp;
  <a href="#run-from-source">Run from source</a> &nbsp;·&nbsp;
  <a href="#license">License</a>
</p>

<img src="docs/images/app-translate.webp" width="860" alt="Rowsetta translating a column of Vietnamese rental listings into English and Japanese">

</div>

## What it does

| Area | What it does | |
|---|---|:---:|
| Open | Reads CSV, TSV, JSON, JSONL and SQLite. | 5 formats |
| Translate | Adds one new column per language, using Chrome's on-device translator. | 16 languages |
| Label | A local AI model fills columns you describe in plain words. | 8 models |
| Chart | Builds filters and charts from the columns your file has. | |
| Export | Saves the result as CSV or JSON, or over the original when you choose. | |

No payment, no account, no API key.

## Install

1. Download the zip from [Releases](https://github.com/Galaxy-GunPowder/rowsetta/releases/latest).
2. Extract it anywhere.
3. Run `Rowsetta.exe`.

The first start sets up two things:

| Step | What happens | |
|---|---|:---:|
| Google Chrome | If it is missing, the app links to Google's download. | |
| AI model | Pick one to download, or skip it. | 0.5 to 5.8 GB |

Translation runs on Windows 10 and 11. Labeling also needs an NVIDIA card with 4 GB of memory.

## Run from source

```powershell
git clone https://github.com/Galaxy-GunPowder/rowsetta
cd rowsetta
python -m pip install -e .
python -m rowsetta.app
```

Run the tests:

```powershell
python test_gate.py
python test_pipeline.py
```

Build the Windows zip, from a clean virtual environment:

```powershell
python -m pip install -e . pyinstaller
python build.py
```

## How it works

| File | Job |
|---|---|
| `rowsetta/gate.py` | First-run setup and the local web server. |
| `rowsetta/viewer.py` | The app's data routes. |
| `rowsetta/static/` | The interface: plain HTML, CSS and JavaScript. |
| `rowsetta/sources.py` | Reads every file format. |
| `rowsetta/engine.py` | Drives Chrome's Translator API. |
| `rowsetta/columns.py` | Translates columns; also a command line tool. |
| `rowsetta/enrich.py` | Fills columns with a local AI model. |
| `rowsetta/extensions.py` | Loads optional add-ins from the data folder. |

Machine translation loses detail: `Giá 8tr5/tháng` once came back 500,000 VND short.
That is why results go in a new column and the original stays.

## License

[Mozilla Public License 2.0](LICENSE). The Rowsetta name and logo are not covered by it.
