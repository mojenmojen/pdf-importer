---
name: import-pdf
description: Process PDFs from the import directory using Google Cloud Document AI, outputting Markdown and JSON to the output directory.
argument-hint: [filename.pdf]
allowed-tools: Bash, Read, Glob
---

# PDF Import via Google Cloud Document AI

You are processing PDF files into AI-friendly Markdown and structured JSON using Google Cloud Document AI.

**Input:** $ARGUMENTS (optional — a specific PDF filename in the `import/` directory)

## Step 1: Check for PDFs

List the PDFs available in the import directory:

```
ls /Users/mojen/dev/pdf-importer/import/*.pdf
```

If `$ARGUMENTS` is provided, verify that specific file exists in `import/`. If no PDFs are found, tell the user to place PDF files in `/Users/mojen/dev/pdf-importer/import/` and stop.

## Step 2: Verify environment

Check that the `.env` file exists with the required configuration:

```
test -f /Users/mojen/dev/pdf-importer/.env && echo "Config OK" || echo "Missing .env — copy .env.example to .env and fill in your GCP credentials"
```

If `.env` is missing, show the user what they need to configure and stop.

## Step 3: Process the PDFs

Run the processing script. If `$ARGUMENTS` was provided, pass it as an argument. Otherwise, process all PDFs in the import directory.

```
cd /Users/mojen/dev/pdf-importer && .venv/bin/python process_pdf.py $ARGUMENTS
```

## Step 4: Report results

After processing completes:

1. List the output directory structure — each PDF gets its own subfolder in `output/`
2. For multi-chapter documents (books), note that the output was split into per-chapter files and point the user to `00 - Index.md` for the table of contents
3. For short documents, note the `.md`, `.raw.txt`, and `.json` files
4. Offer to read or summarize any of the output files

If any errors occurred during processing, report them clearly.
