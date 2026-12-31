# Send to Readwise (`calibre-readwise`)

A Calibre GUI plugin that exports or converts selected books to EPUB—embedding the latest Calibre metadata and cover—and uploads them to **Readwise** via the official Readwise Books API v1 Uploads endpoint. Books uploaded this way appear automatically in both **Readwise Reader** and **Readwise Books**, with highlights and reading progress synced across both apps.

## Features

- **Automatic EPUB export or conversion**: Uses an existing `EPUB` format if present, or converts from the highest-priority available format (e.g. `AZW3`, `MOBI`, `PDF`, `HTML`, etc.) using Calibre's `ebook-convert` pipeline in a background job.
- **Metadata & cover embedding**: Optionally writes your latest Calibre title, authors, identifiers (ISBN), tags, description, and cover image into the exported EPUB without altering your library copy unless configured.
- **Syncs to both Readwise Reader and Readwise Books**: Uses Readwise's official 3-step EPUB upload flow (`POST /books/api/v1/uploads` -> `PUT` to S3 presigned URL -> `POST /books/api/v1/uploads/complete`) and optional status polling (`GET /books/api/v1/uploads`).
- **Shelf selection**: Click the toolbar button to send to your default shelf, or open the dropdown menu (`Send to Shelf`) to pick `Want to Read`, `Currently Reading`, `Finished`, `Did Not Finish`, `Interested`, or `Paused`.
- **Optional library updates**: Optionally save newly converted EPUBs back into Calibre and/or apply a custom Calibre tag (such as `readwise`) to uploaded books.

## Requirements

- Calibre 6.0 or newer (tested on Calibre 9.19 / Python 3.14).
- A Readwise account with a personal access token from [https://readwise.io/access_token](https://readwise.io/access_token).

## Building & Installing

1. Package the plugin zip:
   ```bash
   python3 build.py
   ```
   This creates `dist/calibre-readwise.zip`.

2. Install into Calibre:
   - **CLI (recommended on macOS/Linux)**:
     ```bash
     python3 build.py --install
     ```
   - **GUI**:
     1. Open Calibre -> **Preferences** -> **Plugins**.
     2. Click **Load plugin from file** and select `dist/calibre-readwise.zip`.
     3. Restart Calibre.

3. Add the **Send to Readwise** button to your toolbar if Calibre didn't place it automatically (**Preferences -> Toolbars & menus**).

## Configuration

Open the plugin dropdown menu (**Send to Readwise -> Configure...**) or configure it from **Preferences -> Plugins**:

- **Access token**: Paste your personal Readwise access token from [https://readwise.io/access_token](https://readwise.io/access_token) and click **Test Connection**.
- **Default shelf**: Shelf assigned when clicking the main **Send to Readwise** button (`want_to_read` by default).
- **Embed latest Calibre metadata and cover into exported EPUB**: Enabled by default.
- **Save converted EPUB format back to Calibre library**: When enabled, books converted from another format (like `AZW3`/`MOBI`) also save the generated EPUB into your Calibre library.
- **Wait for Readwise to finish processing uploaded EPUBs**: Polls `GET /uploads` after completing the upload so you get confirmation when the book is `ready`.
- **Tag uploaded books in Calibre**: Optional tag name (e.g. `readwise`) added to books after a successful upload.

## Readwise API Limits

- Maximum EPUB size: **500 MB** per file.
- Upload quota: Readwise allows up to **120 EPUB uploads per hour**. Selecting more than 120 books at once shows a confirmation warning.

## Running Tests

Pure-Python API client unit tests (runnable under both system Python and Calibre's embedded Python):

```bash
python3 -m unittest discover -s tests -p "test_api.py" -v
/Applications/calibre.app/Contents/MacOS/calibre-debug -e tests/test_api.py
```

Full Calibre exporter, zip packaging, plugin loading, Qt ConfigWidget, and end-to-end upload job integration tests:

```bash
QT_QPA_PLATFORM=offscreen /Applications/calibre.app/Contents/MacOS/calibre-debug -e tests/test_exporter_and_plugin.py
```
