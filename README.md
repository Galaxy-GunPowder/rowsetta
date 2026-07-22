# DataViewer

A Windows desktop app that opens a spreadsheet and translates any text column
into any language — **on your own machine**, using Chrome's built-in on-device
translator. No API key, no per-character bill, and the text never leaves your
computer.

**[Download the latest release →](https://github.com/Galaxy-GunPowder/galaxymonster-dataviewer/releases/latest)**  ·  [Product page](https://galaxymonster.site/dataviewer)

## What it does

- Opens **CSV, TSV, JSON, JSONL and SQLite** into one table
- Filter rows, chart a column, read a summary
- Translate any text column into any language Chrome's on-device model supports
- Export back out in any of the supported formats

Translation is written to a **new column** (`body__ja`), never over the original.
Machine translation is lossy in ways that matter — measured on a real listing,
`Giá 8tr5/tháng` came back as "Price 8 million/month", quietly dropping 500,000
VND. So read the translated column, but parse the source.

## Install

1. Download the `.zip` from [Releases](https://github.com/Galaxy-GunPowder/galaxymonster-dataviewer/releases/latest)
2. Extract it anywhere
3. Run `DataViewer.exe`

No installer, no admin rights, no registry keys. Uninstalling is deleting the
folder.

**Requirements:** Windows 10 or 11, and Google Chrome — your own, or one
DataViewer fetches into its own folder if you have none.

### Verify your download

```powershell
Get-FileHash .\DataViewer-0.1.0-win64.zip -Algorithm SHA256
```

Compare against the SHA-256 published on the release.

## Account

DataViewer uses a Galaxy Monster account and a subscription. Sign-in happens on
galaxymonster.site in your own browser — the app never sees your password. You
confirm a pairing code shown in both the app and the browser, and what is stored
on your machine is a device token scoped to that one install.

## About this repository

This repository hosts **release downloads only**. DataViewer is not open source
and no source code is published here.

Bug reports and feedback are welcome in
[Issues](https://github.com/Galaxy-GunPowder/galaxymonster-dataviewer/issues).

---

© Galaxy Monster
