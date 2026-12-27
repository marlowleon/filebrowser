# filebrowser

A self-hosted browser for local files and mounted network shares. The web app serves HTTPS on port 5555. Separate offline workers handle document scanning and media previews. This project is an independent Python implementation inspired by [File Browser](https://github.com/filebrowser/filebrowser). It uses its own API, configuration and identity store.

- Browse folders, search names recursively, upload by drag and drop, download, rename, move, create folders and delete files or empty folders.
- Open Word documents, Excel workbooks, images, PDFs, audio, video and text in the browser. Download the original file separately.
- Switch locations and search each one independently. Each location has its own stars, recent activity and scan history for each account.
- Let people register with OpenID Connect alongside local accounts. Assign read or edit access to selected shares and folders per user.
- Switch between light, dark and device themes at sign-in or under **Theme** in the sidebar. The default follows your device. Your choice is saved in this browser.

## Start with local login

Use a Linux Docker host with Docker Compose v2.24 or newer, Python 3, OpenSSL and a normal user who can run Docker. Run the following from the project directory.

```sh
./setup.sh 127.0.0.1
docker compose up -d --wait
cat private/initial-password
```

Open [https://127.0.0.1:5555](https://127.0.0.1:5555) on that host. For LAN access, supply the host's LAN IPv4 address to the first setup instead of loopback and open the corresponding HTTPS address. The service listens only on the selected host address. Restrict Docker-published ports to trusted clients at the network boundary.

Setup creates an untracked `.env`, the `private/` directory and a dedicated `files/` directory with four empty folders. It preserves existing configuration and credentials on subsequent runs. Run it from a trusted checkout. Keep `.env` and `private/` accessible only to the service operator.

**First sign-in** — The username is `admin` unless changed in `.env`. Read the random password on the server. Use the account menu to change it, verify the new login and remove `private/initial-password`. The running web container sees the Argon2id hash, not this bootstrap file.

**TLS** — Setup issues a one-year self-signed certificate for the supplied IP. Verify the SHA-256 fingerprint printed by setup through a trusted channel. Use a certificate from an authority your devices trust before handling sensitive documents. Replace `private/tls/cert.pem` (full chain) and `private/tls/key.pem` (protected unencrypted key) and restart the web service. Never distribute the private key. To recheck the fingerprint, run the command below.

```sh
openssl x509 -in private/tls/cert.pem -noout -fingerprint -sha256 -dates
```

## Give someone access

Sign in as an administrator. Open **Users** in the sidebar or account menu. Choose **Add user** to create a local account or **Edit** to change an existing local or OpenID account.

1. Choose a username and a unique password of 15–512 characters. Share the password privately. Users can change their own password from the account menu.
2. Under **Local folders**, choose **Add folder**, browse into the folder, then choose **Choose folder**. The user sees that folder as a starting location and can browse all its descendants. You can grant several separate folders. A folder and its parent cannot both be assigned to the same user.
3. Under **Network shares**, choose an access level for each share. **Select all** adds read access to every unselected share and keeps existing edit rights. **Read only**, **Read and edit** and **Clear** set access for the entire list. A search limits all four actions to matching shares. Read-only storage stays read-only. These actions leave local folders and future shares unchanged.
4. Choose **Create user**. A user without any grants can sign in and change their password, but has no files to browse. Clear **Enabled** to prevent sign-in.

| Permission | What the user can do |
| --- | --- |
| No access | The location is hidden and requests for it are denied. |
| Read only | Browse, search, preview, download and manage personal stars. |
| Read and edit | Also create folders, upload, save scans, move, rename and delete within that location. The host and file server still enforce their own permissions. |

Use **Edit** to change access. Remove a local folder with the **×** control or set a share to **No access**. Choose **Save changes** to apply the selection. Saving changes, resetting a password, disabling or deleting an account ends that user's sessions. Deleting an account leaves files in place. Recreating the username gives the new account its own identity and history.

The app stores local account records, Argon2id password hashes and access assignments in `private/auth/accounts.db`. Keep this directory private and back it up with the other authentication files. A local folder grant checks its path and filesystem identity on access. If you move or replace the folder, remove the old grant, save the change, then grant the intended folder. Revoke grants before changing storage or reusing a share ID. Filesystems without creation timestamps rely on device and inode checks, which can be reused.

For automatic OpenID registration, set `AUTH_MODE=both` and `OIDC_AUTO_REGISTER=true` with a configured provider. Leave the two global role lists empty for per-user permissions. Have the person choose **Continue with OpenID** once. After successful authentication their account appears in **Users** with no file access. Choose **Refresh users** if the panel was already open.

Choose **Edit**, verify the exact issuer and subject with the identity provider, then assign folders and shares. Users sign in again after a permission change. Display names can be identical across accounts. OpenID accounts have no local password. Turning off **Allow sign-in** signs the person out of Filebrowser and blocks access here until you enable them again. Their identity provider account and saved assignments remain intact. **Delete** removes the grants and allows a fresh registration while automatic registration is enabled.

### Make someone an administrator

In **Users**, choose **Edit**, check **Administrator** and choose **Save changes**. You can also check **Administrator** while creating a local account. The person must sign in again to use the new role. New and existing users keep their previous permissions unless you promote them.

Administrators can manage other users and administrators, including promoting, demoting, disabling and deleting accounts. They can access all local files and eligible shares, including new shares, and make changes wherever storage permits. Clearing **Administrator** restores the person's saved folder and share assignments. The original administrator configured by `LOCAL_USERNAME` stays outside the managed list. Other administrators cannot change that account or its password.

If a deployment explicitly marks any share `local_only`, OpenID administrators cannot access those shares, manage accounts with those grants, or create or take over a local administrator with access to them.

## View files

Select a file name or choose **Preview** in its menu. Viewers use the same read permissions as downloads. **Download** always retrieves the original file.

| File | Viewer |
| --- | --- |
| PNG, JPEG, GIF, WebP, AVIF, BMP, ICO | Browser image viewer with zoom and fit controls. **Smart Scan** is available for eligible photos. |
| Apple HEIC and HEIF | The offline worker converts a still image to JPEG for display. |
| PDF | Read one rendered page at a time. Select a page number, use the arrows or zoom in. Text selection, interactive forms and password entry are unavailable. |
| Word (.docx, Word 97–2003 .doc) | Read rendered pages, move between them and zoom in. The worker converts a temporary copy with LibreOffice Writer. Fonts and page breaks can differ from Microsoft Word. |
| Excel (.xlsx, .xlsm, .xls) | Choose a visible worksheet, browse rows and columns, or enter a cell address such as **AI121** and press Enter. Select a cell to read its value above the grid. |
| MP4, QuickTime MOV, WebM, MKV, HEVC/H.265 and other common video formats | Play in the browser. **Compatibility mode** converts video to a WebM stream with VP8 and Opus if native playback fails. A separate seek bar jumps within the source when its duration is available. |
| MP3, WAV, AAC, M4A, FLAC, Ogg and other common audio formats | Play in the browser with an MP3 conversion option for incompatible audio. |
| Text, source code and other files | Read plain text or inspect binary data as hexadecimal in 32 KiB sections. The viewer displays markup literally. |

Office previews are read-only and run on your server. The worker does not execute macros, follow external links or recalculate spreadsheet formulas. Excel shows saved results, or formula text in modern workbooks when no saved result exists. The grid shows cell data with common number and date formats. Charts, styling and merged-cell layouts may differ or be absent. Hidden sheets are omitted from the picker. Anyone with read access can still download the entire workbook.

Office input is limited to 32 MiB per file. Password-protected files, unsupported embedded objects, active Word content and excessively large expanded archives can prevent preview. Excel supports up to 256 sheets and loads up to 100 rows by 32 columns per request. The worker shortens long values with an ellipsis if needed to keep a grid response under 2 MiB.

The browser requests byte ranges for native playback. Converted streams depend on browser codec support and server capacity. The preview worker accepts two simultaneous jobs and has no network, credentials or storage mounts. The web service sends it an open read-only file descriptor after checking the selected location. PDF rendering supports up to 256 MiB and 10,000 pages, HEIC input up to 64 MiB, and rendered images up to 16 MiB each. Converted video is limited to 1280 × 720 at up to 30 fps. A conversion stream can run for up to six hours. Originals stay unchanged.

**Upgrading an existing installation** — Run the following commands from the project directory as the service operator. The new socket directory must be writable by the configured service UID. Restarting the web app ends active sessions.

```sh
mkdir -p -m 700 private/preview
docker compose up -d --build --wait
```

## Smart Scan

Choose **Start scan**. If you're browsing a read-only location, choose a writable destination first. Smart Scan is available when you have at least one location with edit access. Take a photo, import JPEG, PNG or WebP images, or open an existing image and choose **Smart Scan**. Camera access requires a supported browser, a trusted secure origin and camera permission. File import is also available on mobile.

1. Keep all four paper corners in view. Smart Scan detects the page, crops away the background and corrects perspective. Check the preview. If edges are unclear, it keeps the full photo. Under **Crop**, drag the corners or use the arrow keys to adjust. **Auto** restores detected edges and **Use full photo** resets the crop.
2. Rotate, adjust the filter, add or reorder pages, and review the preview.
3. **Save to** shows the current destination. Select it to search your writable shared drives and local locations. Use **Folder** to browse or create a folder. You start in the current folder when it is writable. Changing drives resets the folder to the root of the selected location.
4. Enter a name. Save a multipage PDF with optional English text recognition, or a single JPEG. The original file remains unchanged. The service refuses to overwrite an existing name. If a drive is unavailable, keep the scan open and choose another destination to retry.

The worker uses OpenCV for perspective correction and Tesseract for searchable PDFs. OCR adds a text layer to the PDF, while the workspace search matches file names. Check important values against the original. Input limits are 12 pages, 16 MiB and 24 megapixels per image, 64 MiB in total. Output images are scaled to at most 3,000 pixels per side. One scan operation runs at a time. The worker has no network, credentials or access to the files volume. Image processing runs on the server.

## Configuration

Edit `.env`, then apply changes with `docker compose up -d --force-recreate --wait`. Restarting the web process ends all sessions and pending sign-ins.

| Setting | Purpose |
| --- | --- |
| `BIND_IP`, `APP_URL` | Host IPv4 address and exact HTTPS origin, including port. The Host and Origin headers must match. Use the matching certificate. |
| `LAN_LOGIN_IP` | Optional private IPv4 address for local login on port 5555 when `APP_URL` points to a proxy. Use the bound LAN address and a certificate covering it. Disabled in OIDC-only mode. Sign-in sessions and POST origins are specific to each host. |
| `DATA_DIR` | Host folder or directory on a mounted drive. Defaults to `./files`. |
| `DATA_VOLUME` | Existing Docker volume name. A nonempty value takes precedence over `DATA_DIR`. |
| `LOCATIONS_DIR` | Optional dedicated parent directory containing one child per extra location. |
| `FILE_LOCATIONS` | JSON list of locations to offer alongside Local files. Defaults to an empty list. |
| `RUN_UID`, `RUN_GID` | Same non-root numeric user and group for both containers. Setup uses the invoking account. |
| `MAX_UPLOAD_MIB` | Per-file upload limit. Defaults to 1,024 MiB. The service also reserves 256 MiB of free space. |
| `AUTH_MODE` | `local`, `oidc` or `both`. Local is the default. |
| `OIDC_AUTO_REGISTER` | Set to `true` to register new OpenID identities with no initial file access. The default `false` stops new registrations. Existing managed identities retain their access until disabled or deleted. |
| `LOCAL_USERNAME` | The local administrator. Reserve a unique name for this account. Changing it also changes its personal library identity. |

### Choose where files are stored

Set `DATA_DIR` or `DATA_VOLUME` in `.env` to choose the primary storage for uploads, downloads and Smart Scan. The web container sees it at `/files` and the interface calls it **Local files**.

| Storage | `DATA_DIR` | `DATA_VOLUME` |
| --- | --- | --- |
| Default project folder | `./files` | Leave empty |
| Host folder | `/srv/documents` | Leave empty |
| Mounted drive or network share | `/mnt/share/documents` | Leave empty |
| Existing Docker volume | Ignored | `filebrowser-data` |

Relative paths start at the project directory. For a drive or share, mount it on the Docker host first. Select an existing subfolder that exists only on that drive so an absent mount cannot redirect writes to the host disk. Confirm the filesystem supports Linux atomic no-replace rename. For a [Docker volume](https://docs.docker.com/reference/compose-file/volumes/#external), use the exact name shown by `docker volume ls`. Compose requires the volume to exist and leaves ownership and contents intact.

Grant `RUN_UID` and `RUN_GID` access to the chosen storage. The source must be writable for uploads and scanning. Keep application code, credentials, databases and system directories outside the shared root. Administrators and configured global OpenID readers and writers can browse the primary root. Regular managed users see only assigned subfolders.

Apply the change from the project directory. This signs out active sessions.

```sh
docker compose up -d --force-recreate --wait filebrowser
```

Switching storage does not move or delete files. Reapply the previous settings to return to the original files. Account settings, stars and recent activity stay in `private/auth/`. Library entries match by relative path, so a matching path in another root can inherit a star or history entry.

### Add network shares alongside Local files

Mount the shares on the Linux host. Keep the SMB login in a protected host credentials file outside this project. Create a dedicated parent directory that contains only the mounts intended for the web service. For example, mount `//nas.example.org/Team` at `/srv/filebrowser-shares/team` and `//nas.example.org/Archive` at `/srv/filebrowser-shares/archive`. Add the following two lines to the private `.env` and recreate the web service.

```dotenv
LOCATIONS_DIR=/srv/filebrowser-shares
FILE_LOCATIONS='[{"id":"team","label":"Team","filesystem":"cifs","source":"//nas.example.org/Team","writable":true,"local_only":true},{"id":"archive","label":"Archive","filesystem":"cifs","source":"//nas.example.org/Archive"}]'
```

- Each `id` selects a direct child of `LOCATIONS_DIR`. Use 1–64 lowercase letters, digits, underscores or hyphens, starting with a letter or digit. Keep IDs and display labels unique. The ID `local` is reserved. Use a new ID when replacing a share to avoid inheriting old history. Up to 128 extra locations are supported.
- Extra locations default to read-only for the administrator and global OpenID roles. Set `writable` to `true` to allow writers to make changes where the server permits. All requests to an SMB share use its host mount credentials. Enforce server permissions there, including access to trash by other SMB clients.
- For shares you want to assign individually, add `"require_grant":true` to each entry. Administrators can access these shares and assign them to managed local and OpenID users. Global OpenID roles cannot access them. Use `"local_only":true` to exclude all OpenID accounts, including those with previous assignments. Regular managed accounts always require a grant.
- For a network share, specify both `filesystem` (`cifs`, `smb3`, `nfs` or `nfs4`) and the exact `source` as mounted. Check with `findmnt --mountpoint /srv/filebrowser-shares/team -o FSTYPE,SOURCE`. These checks prevent writes into a missing mount's local directory or a different export. Leaving both fields out allows ordinary directories.
- The web container receives the parent directory at `/shares` with one-way mount propagation (`rslave`). Use a host filesystem with shared propagation so newly mounted shares reach the running service. Keep host credentials, app state and unrelated mounts outside this directory. The scanner has no access to it.
- After sign-in, choose **Local files** above the file list or use **Location** in the sidebar. Choose a share before uploading. In Smart Scan, use **Save to** to switch locations and **Folder** to choose a destination within that location. Moves, search, stars and history stay within one location. If a share is unavailable, choose **Retry** after restoring the host mount, or switch back to **Local files**.

### OpenID Connect

The public checkout is fully usable in local mode. OpenID requires the separately maintained **private FastAPI OpenID tool**. Install its reviewed `openid_tool.py` on the Docker host and give the service user read permission. Compose mounts just this file read-only. The default path points to an empty module for local mode. The web image already includes the Python dependencies. Recreate the web container after updating the helper.

Use a confidential authorization-code client with PKCE S256, a signing key, HTTPS discovery and `openid profile email` scopes. The helper requires provider endpoints on the same HTTPS authority as the issuer. Use `https://files.example.org:5555/auth/oidc` for automatic sign-in. Register the exact callback `https://files.example.org:5555/auth/callback`, the root URL including the trailing slash for post-logout redirects and, if supported, `https://files.example.org:5555/auth/logout/backchannel` for signed logout events. Substitute your actual HTTPS origin.

```dotenv
APP_URL=https://files.example.org:5555
AUTH_MODE=both
OIDC_TOOL_PATH=../tools/openid/openid_tool.py
OIDC_ISSUER=https://id.example.org/application/o/files/
OIDC_CLIENT_ID=replace-with-client-id
OIDC_CLIENT_SECRET='replace-with-client-secret'
OIDC_AUTO_REGISTER=true
OIDC_WRITERS=[]
OIDC_READERS=[]
OIDC_ADMIN_REQUIRED_ACR=
```

Filebrowser recognizes a registered identity by the exact issuer, client ID and case-sensitive `sub` claim. Changing any of these creates a separate identity. A matching name or email address never grants access. The optional ACR applies to all OpenID sign-ins. Restrict who can authenticate for this application in your provider.

The optional `OIDC_READERS` and `OIDC_WRITERS` JSON arrays grant **global roles** to specific subjects, for example `OIDC_READERS='["subject-identifier-for-reviewer"]'`. Each subject belongs in only one list. These roles cover the entire primary root and all shares open to OpenID. Writers can also modify writable locations. Listed identities use these roles without automatic registration. An existing managed record takes precedence, including its disabled status. Remove a subject from the lists before deleting a managed record.

With empty lists and automatic registration off, `both` keeps local login available and rejects unknown OpenID users. In `oidc` mode, configure at least one global role or enable registration. The local administrator needs `both` or `local` to manage assignments.

Test provider sign-in, sign-out and permissions in a separate browser while `both` is active. Switch to `oidc` to disable password endpoints. To recover access, a host operator can restore `AUTH_MODE=local` and recreate the web service with a working local hash. If the password is lost, stop the web service, move the hash and any old bootstrap file to secure offline storage, then rerun setup to issue a fresh password.

## Operations and security

- Use storage that supports Linux atomic no-replace rename. Exclude nested bind mounts within a location, untrusted external writers, system folders, service secrets and the Docker socket. The app rejects hidden names and links, and blocks cross-device traversal.
- The app keeps deleted files under `.filebrowser-trash/<timestamp-random>/` in the selected storage. A host administrator can restore files to unused names or purge expired items. Deleted empty folders are removed immediately. Monitor space and set an appropriate retention policy. Use a separate volume with a quota for large workloads.
- Back up each location and `private/auth/` with the web service stopped for a consistent snapshot. Protect backups and TLS keys separately. Interrupted uploads can leave hidden scratch files. Inspect and clean those only with the service stopped.
- Sessions expire after 30 idle minutes or eight hours. The current architecture uses a single web process and one scanner. It does not provide multi-tenant isolation or high availability.
- Inspect `docker compose ps` and `docker compose logs filebrowser` for health and structured audit events. Identifiers and paths are hashed. Protect logs and prevent proxies from recording credentials, cookies or callback queries.
- Treat uploaded content as untrusted. Smart Scan performs document processing. It provides no antivirus screening. Keep clients patched, scan downloads under your organization's policy and avoid exposing this service directly to the internet.
- Review pinned image digests and dependencies regularly. Rebuild with `docker compose build --pull --no-cache` to pick up Alpine package fixes after reviewing changes. Re-run tests and image scans before applying updates. The web dependencies are hash-locked. The workers use Alpine packages, while `scan.txt` pins optional Python development dependencies.

## Development

Use Linux and Python 3.12. The OCR test uses `/usr/bin/tesseract` with English language data. CI tests the scanner and preview worker inside their respective images, including FFmpeg, Poppler, libheif, LibreOffice Writer and the Excel readers.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install --require-hashes --only-binary=:all: -r requirements.txt -r scan.txt -r preview.txt
pip install httpx==0.29.0 ruff==0.17.8 mypy==2.5.0 pip-audit==2.10.1
python -W error -m unittest -v tests.test_api tests.test_users tests.test_storage tests.test_library tests.test_inline tests.test_viewer tests.test_compose
docker build --target scan -t scan-test .
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777,size=256m -v "$PWD/tests:/srv/tests:ro" \
  scan-test python -W error -m unittest -v tests.test_scanner tests.test_worker
docker build --target preview -t preview-test .
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777,size=192m -v "$PWD/tests:/srv/tests:ro" \
  preview-test python -W error -m unittest -v tests.test_preview_worker tests.test_word_preview tests.test_sheet_preview
node --test tests/*.test.mjs
ruff format --check app tests
ruff check app tests
mypy --ignore-missing-imports --check-untyped-defs app tests
pip-audit --disable-pip --no-deps -r requirements.txt -r scan.txt -r preview.txt
```

To refresh the lock files, review the `.in` files, then run `uv pip compile --no-header --generate-hashes --python-version 3.12 requirements.in -o requirements.txt` and the corresponding command for `scan.in`. The tests simulate the OpenID client. A deployment needs separate verification with its registered provider.

Inter and the Lucide icon subset are self-hosted. See [Inter license](app/web/font-license.txt) and [Lucide license](app/web/icons-license.txt).
