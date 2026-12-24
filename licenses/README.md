# Splunk license (optional)

Drop your Splunk license file here as **`splunk.lic`** (for example an NFR license) to
have the local `scm-so1` container load it at startup instead of the 60-day Enterprise Trial.

- The file is **gitignored**. Never commit a license.
- `make up` bind-mounts this directory read-only at `/opt/splunk-licenses` and sets
  `SPLUNK_LICENSE_URI=/opt/splunk-licenses/splunk.lic` **only when `splunk.lic` exists
  and is non-empty**.
- After adding or replacing the file, run `make up` again: Compose recreates the container.
