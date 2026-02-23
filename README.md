# PDF Importer

Converts PDF files to Markdown and JSON using Google Cloud Document AI.

## Features

- Converts PDFs to structured Markdown with headings, lists, and tables
- Outputs raw JSON responses from Document AI
- Extracts plain text (raw, unprocessed)
- Automatically splits multi-chapter documents into per-chapter files with an index
- Detects and removes repeated boilerplate text (headers, footers, watermarks)
- Handles large PDFs by adaptively chunking and re-splitting oversized chunks
- Retries on transient API errors (503, 504, deadline exceeded)

## Setup

1. Create a [Document AI processor](https://cloud.google.com/document-ai/docs/create-processor) in Google Cloud (Layout Parser recommended).

2. Install dependencies:

   ```sh
   pip install -r requirements.txt
   ```

3. Configure your `.env` file (see `.env.example`):

   ```
   GCP_PROJECT_ID=your-project-id
   GCP_LOCATION=us
   GCP_PROCESSOR_ID=your-processor-id
   ```

4. Authenticate with Google Cloud:

   ```sh
   gcloud auth application-default login
   ```

## Usage

Place PDF files in the `import/` directory, then run:

```sh
python process_pdf.py
```

Or specify files directly:

```sh
python process_pdf.py myfile.pdf another.pdf
```

### Output

Results are written to `output/<document-name>/`:

- **Single/short documents** produce `<name>.md`, `<name>.raw.txt`, and `<name>.json`
- **Multi-chapter documents** (3+ heading-1s) produce per-chapter `.md` and `.raw.txt` files, an index, and `full.json`
