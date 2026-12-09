# Modrinth CLI

A single-file, standard-library-only command-line manager for Minecraft mods,
plugins, datapacks, resource packs, shaders, and modpacks.

- **Search & discovery** across Modrinth with facets, tags, filters, and random picks.
- **Safe downloads** with parallel transfers, resumable partial files, SHA512/SHA1
  verification, and a content-addressed disk cache.
- **Declarative packs** with `pack.toml`, reproducible `pack.lock`, pins, sync,
  pruning, outdated checks, and strict exports.
- **`.mrpack` and `.pluginpack`** creation, unpacking, and importing from archives,
  URLs, or an existing instance directory.
- **Static instance detection** for client, server, and proxy directories without
  touching the network.
- **Authenticated write API** for descriptions, projects, versions, gallery images,
  notifications, and follows.
- **Automation friendly**: `--json` output and meaningful exit codes.

## Requirements

- Python 3.9 or newer.
- No runtime packages. On Python 3.11+ the built-in `tomllib` is used for TOML;
  older interpreters use the bundled TOML subset parser.

## Installation

```bash
git clone https://github.com/Dxrmy/modrinth-cli.git
cd modrinth-cli
python3 modrinth.py --help
```

Install as a command:

```bash
python3 -m pip install .
modrinth --help
```

or run the latest `main` directly:

```bash
./run.sh search sodium
```

## Configuration

```bash
python3 modrinth.py init
```

Defaults can also come from the environment:

| Variable | Purpose |
|---|---|
| `MODRINTH_VERSION` | Default Minecraft version |
| `MODRINTH_LOADER` | Default loader |
| `MODRINTH_DEST` | Default instance / mods directory |
| `MODRINTH_TOKEN` | API token (takes precedence over the saved token) |
| `MODRINTH_CLI_CONFIG` | Alternate config file path |
| `MODRINTH_CLI_CACHE` | Alternate cache directory |
| `MODRINTH_API_BASE` | Alternate Modrinth API base URL |
| `CURSEFORGE_API_KEY` | CurseForge API key for `--source curseforge` |
| `CURSEFORGE_API_BASE` | Alternate CurseForge API base URL |

Global flags:

- `--json` — machine-readable output on stdout.
- `--no-cache` — bypass the disk cache for this invocation.
- `--cache-dir DIR` — use a different cache directory.

## Commands

### Discover and inspect

```bash
modrinth search sodium -v 1.20.1 -l fabric --open-source
modrinth search "server utilities" -t mod -l paper -s downloads
modrinth tags loader
modrinth random -t mod -l fabric
modrinth info sodium
modrinth info sodium -p client_side
modrinth versions sodium -v 1.20.1 -l fabric --channel release
modrinth changelog sodium -c 3
modrinth inspect project sodium --json
modrinth inspect version <version-id> --json
modrinth inspect user Dxrmy --json
```

`versions` and downloads prefer stable `release` versions unless `--channel beta`
or `--channel alpha` is passed explicitly.

### Download and install

```bash
# One or more projects, with required dependencies
modrinth download sodium iris -v 1.20.1 -l fabric -d ./mods -R

# Server plugins
modrinth download luckperms -v 1.20.1 -l paper -d ./plugins --side server

# Bulk install from a slug list file
modrinth install mods.txt -v 1.20.1 -l fabric -d ./mods -R -j 8

# Re-download a specific version
modrinth download sodium --version-id <id> -d ./mods
modrinth download sodium --version-number 0.5.11 -d ./mods
```

URLs and filenames are routed automatically:

| Kind | Directory |
|---|---|
| Mod | `mods/` |
| Plugin (Paper, Purpur, Spigot, Bukkit, Folia, Velocity, BungeeCord, Waterfall, Sponge, Leaf, Pufferfish) | `plugins/` |
| Datapack | `datapacks/` |
| Resource pack | `resourcepacks/` |
| Shader | `shaderpacks/` |

### Manage an instance

```bash
modrinth scan -d ~/.minecraft/mods
modrinth list -d ~/.minecraft/mods
modrinth why sodium -d ~/.minecraft/mods
modrinth remove sodium -d ~/.minecraft/mods --yes
modrinth upgrade ./mods/sodium.jar -v 1.20.1 -l fabric
modrinth upgrade-all -d ./mods -v 1.20.1 -l fabric -y
modrinth deps sodium -v 1.20.1 -l fabric --depth 2
modrinth doctor -d ~/.minecraft
modrinth cache status
modrinth cache clear
```

`doctor` checks CLI connectivity/config, `pack.toml` health, and the target
instance (corrupt archives, stale `.part` files, duplicates, missing
dependencies, and wrong-side mods).

### Static instance detection

Detection only inspects files; it never calls the API.

```bash
modrinth instance detect -d ./server
modrinth instance init -d ./server --kind server --loader paper
modrinth instance init -d ./client --kind client --loader fabric --ready
modrinth instance init -d ./proxy --kind proxy --loader velocity
```

Detection uses marker files, directory layout, and heuristic scoring:

- **Client**: `options.txt`, `versions/`, `libraries/`, `saves/`, `mods/`.
- **Server**: `server.properties`, `eula.txt`, `server.jar`, `world/`, `plugins/`.
- **Proxy**: `velocity.toml`, `forwarding.secret`, `waterfall.yml`, `bungeecord/`.

`instance init` writes a `.modrinth-cli-instance.json` marker recording the kind,
loader, name, and whether the instance is a placeholder. Existing markers are
respected unless `--force` is passed. A placeholder has the skeleton files but
no real server jar, world, or installed content; a ready instance has evidence
of actual use.

### Declarative packs (`pack.toml` + `pack.lock`)

```bash
# Create a modpack or a server-oriented pluginpack
modrinth pack init "My Pack" -v 1.20.1 -l fabric
modrinth pack init "My Server" -v 1.20.1 -l paper --type pluginpack

# Add projects from several sources
modrinth pack add sodium
modrinth pack add iris --pin
modrinth pack add owner/repo --source github --version v1.2.3
modrinth pack add jei --source curseforge
modrinth pack add localmod --source local --version ./jars/localmod.jar
modrinth pack add tweaks --datapack --version ./zips/tweaks.zip

# Resolve, install, and prune
modrinth pack lock
modrinth pack sync -d ./instance -R -j 8
modrinth pack outdated
modrinth pack update --unpin
modrinth pack list
modrinth pack validate
modrinth pack credits --format md
modrinth pack licenses
modrinth pack audit --strict
```

Version specs accepted by `pack add` include `latest`, `id:<version-id>`,
`version:<version-number>`, or a bare version number. `--pin` resolves the
current best version immediately and stores `id:<version-id>` so builds remain
reproducible.

`pack.lock` records resolved versions, filenames, paths, hashes, environment
metadata, and a manifest fingerprint. `sync` rebuilds the lock, downloads files,
copies local files, removes stale files (disable with `--no-prune`), and clears
stale `.part` files.

`pack export` writes a standard `.mrpack` by default. It is strict about hashes:
entries without SHA1 and SHA512 hashes require `--allow-unhashed`.

### `.pluginpack`

`.pluginpack` is a server-oriented sibling of `.mrpack` that uses the same zip
structure and file schema:

```text
pluginpack.index.json
overrides/            # shared files
server-overrides/     # server-only files
plugins/...           # indexed plugin jars
```

The index adds `"environment": "server"` and marks every file as
`{"client": "unsupported", "server": "required"}`. Unlike `.mrpack`, it can
describe Paper, Purpur, Velocity, and other server platforms directly in
`dependencies`. Client overrides are never included.

```bash
modrinth pack export -f pluginpack -o MyServer.pluginpack
modrinth unpack MyServer.pluginpack -d ./server
```

### Import

```bash
modrinth pack import pack.mrpack
modrinth pack import server.pluginpack --force
modrinth pack import https://example.com/pack.mrpack
modrinth pack import ~/.minecraft --name "Imported Client"
```

Imports resolve files back to Modrinth versions by SHA512 (falling back to
SHA1), write `pack.toml` with pinned version IDs, extract overrides, and generate
`pack.lock`. Server-side imports ignore `client-overrides/`. Archive paths are
validated against absolute paths and `..` traversal.

```bash
modrinth unpack pack.mrpack -d ./instance --side server
modrinth unpack pack.mrpack -d ./instance --side client
```

When `--side` is omitted, `unpack` detects the destination instance kind. It
skips files marked unsupported for that side and extracts the matching override
directories.

### Authenticated write API

Create a token in Modrinth account settings, then:

```bash
modrinth auth login                 # hidden prompt
modrinth auth login --token TOKEN
modrinth auth status
modrinth auth whoami
modrinth auth logout
```

Tokens are saved to the config file with mode `0600`. `MODRINTH_TOKEN` overrides
the saved token. A token is validated against `/user` before it is saved; a
rejected token is never stored.

Project and version management:

```bash
# Sync a README/body into a project description
modrinth sync-description my-project README.md
modrinth sync-description my-project README.md --dry-run

# Create or update project metadata
modrinth project create --name "My Project" --slug my-project \
  --summary "Short summary" --body-file README.md --icon icon.png \
  --type mod --license mit --client-side required --server-side optional
modrinth project update my-project --title "New Title" --status approved \
  --body-file README.md --icon icon.png --category optimization

# Upload a version and its files
modrinth version upload my-project build/my-project.jar \
  --name "1.2.0" --version-number 1.2.0 \
  --changelog-file CHANGELOG.md \
  --game-version 1.20.1 --loader fabric --version-type release
modrinth version upload my-project build.jar --name test --version-number 0.0.0 \
  --game-version 1.20.1 --loader fabric --dry-run

# Gallery
modrinth gallery list my-project
modrinth gallery add my-project screenshot.png --title "Gameplay" --featured
modrinth gallery remove my-project <image-id>

# Notifications and follows
modrinth notifications
modrinth notifications --mark-read
modrinth follow project sodium
modrinth follow user Dxrmy --undo
```

`version upload` accepts repeated `--game-version` and `--loader` flags and an
optional `--dependency project_id:version_id[:required|optional|incompatible]`.
Use `--dry-run` to print the payload without creating a version.

## JSON and exit codes

Every read command and most write commands support `--json`:

```bash
modrinth --json search sodium -n 3
modrinth --json pack list
modrinth --json instance detect -d ./server
```

Exit status is `0` on success and `1` on failure, so commands compose cleanly in
scripts and CI. Network failures, missing files, invalid manifests, strict export
errors, failed audits, and rejected tokens all produce a non-zero exit.

## Development

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

The suite covers every command, HTTP retries and auth headers, caching,
downloads, pack locking and export, imports, instance detection, credits, and
the write API. CI runs it on Python 3.9 through 3.13.

## License

MIT. See [LICENSE](LICENSE).
