# Proposal: Signed Patch Distribution for Packaged Releases

**Status:** Draft
**Author:** Rubén Gómez
**Date:** 2026-12-25
**Related:** Nexus install protocol v0 (`ainara/framework/nexus_installer.py`, self-signed
`.well-known` docs), Nexus identity scheme (`framework/nexus_licensing.py`,
`canonical_manifest_bytes` / `verify_manifest_identity`), build pipeline
(`scripts/_build.py`, `scripts/pyinstaller/servers.spec`), Polaris packaging
(`package.json` / electron-builder).

---

## 1. Problem

Every release — including a one-line patch (0.12.0 → 0.12.1) — currently
requires users to download the entire packaged application: the full
electron-builder artifact **plus** the PyInstaller servers payload
(`bin/servers`, hundreds of MB with Whisper/Kokoro model support files).
For patch releases this is almost pure waste: the overwhelming majority of
changed files is identical to the previous release.

## 2. Why per-file patching is viable here (build-layout facts)

The distribution is two layers with very different patchability:

1. **Polaris (Electron).** electron-builder already emits `.blockmap` files
   and the project depends on `electron-updater`, which performs
   differential downloads between releases. Nothing new to build — this
   layer's patch story is "verify blockmaps stay published alongside every
   GitHub release artifact". Out of scope below except for one policy note.

2. **PyInstaller servers.** `servers.spec` builds **onedir** bundles with
   `noarchive=True` (Analysis, line ~447). Consequence (verified against a
   local `dist/pybridge` build): pure-Python modules ship as **individual
   `.pyc` files** under `_internal/` (e.g. `_internal/hashlib.pyc`,
   `_internal/srsly/__init__.pyc`), not inside a PYZ archive. There is no
   `base_library.zip` in the shipped tree. Native `.so`/`.pyd` and data
   files are loose too.

   A onedir build is therefore a **file-addressed tree**, and a patch can
   be expressed as per-file replace/add/delete operations — no archive
   surgery anywhere.

The only content that is *not* per-file swappable is the **exe stub**
(`orakle`, `pybridge`, `bureau`, `sentinel` binaries: bootloader + the
entry-point script's TOC embedded inside the exe). Per the decision below,
we do not patch exes at all — a release that changes them is a full package.

## 3. Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Exe stubs in patches | **Never.** Any change to an entry script, `runtime_hook.py`, pinned PyInstaller, or CPython version → full package release | Eliminates the only un-patchable artifact class; dramatically simplifies installer (no exe-in-place replacement, no stub consistency checks) |
| Patch granularity | **Whole `servers/` tree** (all four servers), never per-server | `MERGE` shares dependencies across the four analyses; a shared module changes the same `.pyc` in every tree. Whole-tree patches keep the artifact consistent by construction |
| Full builds | **Still happen every release.** Patches are *derived* artifacts generated from a completed, smoke-tested full build | The full build produces the target manifest and the verification baseline; patches save user bandwidth, not build effort |
| Trust / signing | Reuse the **Nexus identity scheme verbatim**: canonical JSON (`sorted keys`, compact separators, `signature` excluded) signed with the release ed25519 key; verified via `verify_manifest_identity` | One identity/trust model across app and servers distribution; no new crypto |
| Safety property | After applying a patch, the resulting tree must hash **byte-identically to the target version's full manifest**; any mismatch → discard and fall back to full download | "Patched result == fresh full install" is provable, not assumed; partial/corrupt states can never ship |
| Version semantics | A `x.y.z` **patch release** must not change CPython minor version, PyInstaller version, or the `_shadowed_libs` strip list — otherwise it is a full release by definition | `.pyc` marshal format and TOC/archive conventions are toolchain-version-specific; the Dockerized builder (`BUILDER_IMAGE`, glibc-audited) already provides Linux reproducibility — pin the same for win/mac |
| Base coverage | Patch chains are published against the **last 2 base versions**; older bases take the full download | Bounds the artifact matrix; chains stay short |
| Version display | A patch must **fully replace the displayed version**: all version-bearing artifacts ship inside the patch's file set, plus an explicit post-apply `/health` version smoke-check before the swap commits. Layers update in lockstep (see §4.6) | The user must never see a version older than the applied patch — a half-updated install that behaves like 0.12.0 but claims to have patched is a correctness bug, not a cosmetic one |

## 4. Design sketch

### 4.1 Manifest format (per release version)

Emitted by `scripts/_build.py` after the existing post-COLLECT verifier
walks `dist/servers/` (the verifier already enumerates the tree — extend it,
don't duplicate it):

```jsonc
{
  "type": "ainara-servers-manifest",
  "protocol": 1,
  "version": "0.12.1",
  "platform": "linux-x86_64",          // current_platform_tag() convention
  "files": {                            // relative path -> identity
    "orakle": {"sha256": "…", "size": 2457600},
    "_internal/ainara/framework/core.pyc": {"sha256": "…", "size": 48211},
    "…": {}
  },
  "signature": "…"                      // ed25519 over canonical JSON (files+identity fields)
}
```

`files` covers the whole `servers/` tree (all four servers), excluding
nothing — the exe stubs are manifested even though they are never patched
(the manifest is also the verification baseline for full installs).

### 4.2 Patch artifact (per `base → target` pair)

A zip published alongside the full package for each covered base:

```jsonc
// patch.json (inside the zip, signed same scheme)
{
  "type": "ainara-servers-patch",
  "protocol": 1,
  "base": "0.12.0",
  "target": "0.12.1",
  "platform": "linux-x86_64",
  "target_manifest_sha256": "…",        // binds the patch to its target manifest
  "ops": {
    "changed": ["_internal/ainara/framework/core.pyc", "…"],
    "added":   ["_internal/newdep/__init__.pyc", "…"],
    "deleted": ["_internal/olddep/__init__.pyc"]
  },
  "signature": "…"
}
```

The zip contains each changed/added file at its relative path inside
`servers/`. The patch does **not** carry hashes for individual files — the
target manifest (downloaded and verified first) is the single authority for
post-apply verification.

### 4.3 Discovery channel

Same pattern as the Nexus installer: a self-signed description doc at
`https://<host>/.well-known/ainara-updates.json` listing current version,
target manifests, and patch artifacts per covered base. Transport rules
identical to protocol v0 (https enforced off-loopback, doc signature →
artifact sha256). Whether the host is the existing GitHub releases channel
or a dedicated endpoint is an open question — the installer should accept
either URL source.

### 4.4 Apply flow (executor: Polaris services manager, services stopped)

1. Fetch update doc → verify doc signature (fail-closed, mirrors
   `nexus_installer`).
2. Fetch target manifest → verify signature; remember its sha256.
3. If a patch for our installed base exists: fetch patch zip → verify doc
   signature + artifact sha256 + `target_manifest_sha256` binding.
4. **Base verification:** hash the installed `servers/` tree against the
   *base* manifest (fetched/verified the same way). Any drift (user-edited
   files, previous failed patch, exotic install path) → abort patch path,
   fall back to full.
5. Apply into a **staged directory** (copy-on-write semantics: copy base
   tree or hardlink, then mutate per `ops`).
6. **Target verification:** hash the staged tree — must equal the target
   manifest exactly. Mismatch → discard staged tree, fall back to full.
7. **Atomic swap** (rename) into place, matching the Nexus installer's
   atomic-swap contract; previous tree kept for one boot cycle as rollback.

The staged-apply + full-tree-target-verification design means there is no
partial-update state the app can ever boot into, and no need for an
undo/rollback file format: rollback is simply "old tree still on disk".

### 4.5 Polaris layer policy note

electron-updater differential downloads require `.blockmap` artifacts to be
published with every release and strictly increasing versions. Add a release
checklist item verifying this; no code change expected.

### 4.6 Version & release-notes coherence

An applied patch must make the whole install *read* as the target version,
not just behave like it. The version-bearing surfaces and how each is
covered:

1. **Servers layer version** — `ainara/framework/__init__.py` `__version__`
   (also `__version_info__`), compiled to `_internal/ainara/framework/__init__.pyc`
   and reported by Orakle `GET /health`. As a Python-code change it is
   naturally part of the patch's file set; the rule is simply that
   `update_version.sh`-bumped version constants are never exempted from the
   patch diff. Additionally, the applier performs a **post-apply smoke
   check** before committing the swap: boot the staged tree, confirm
   `/health` reports the patch target version, then swap.
2. **Release notes** — `resources/CHANGES.md` ships **inside the servers
   payload**; the Wizard welcome screen resolves it at runtime from
   `<resources>/bin/servers/_internal/resources/CHANGES.md` (packaged) via
   `polaris/framework/config.js`. Because that path is part of the manifested
   tree, every patch **carries its own CHANGES.md** as an ordinary changed
   file — after respawn, the Wizard renders the target version's notes. No
   special transport needed; the only rule is that the pack pipeline fails
   the release if `CHANGES.md` is missing from the patch's `ops` when the
   target version changed it.
3. **Polaris layer version** — `app.getVersion()` (package.json inside the
   Electron app) and the splash `>Version x<` line are NOT in the servers
   tree; they are updated by the electron-updater path. Hence the lockstep
   rule: **a patch release always updates both layers** — Polaris via its
   own updater (differential via blockmaps), servers via the patch artifact.
   The update doc's declared version is the single authority; if either
   layer cannot reach the target version, the applier treats the update as
   incomplete (services keep the previous tree, and Polaris re-offers the
   update).

The combination guarantees: displayed bundle version (Electron), reported
backend version (`/health`), and welcome-screen release notes all reflect
the same target version after a patch — and the byte-identity verification
(§4.4 step 6) already ensures the *content* matches a fresh 0.12.1 install,
so there is no divergence possible between what the version claims and what
the code is.

## 5. Non-goals

- **Binary/block-level diffing (bsdiff, xdelta, Courgette-style).** Per-file
  replacement already reduces a typical patch to megabytes; content-level
  diffing adds toolchain and corruption-recovery complexity for marginal
  gain.
- **Exe stub patching** (see Decisions).
- **PYZ/archive surgery.** Not applicable with `noarchive=True`.
- **Per-server patches.**
- **Patching user-writable state** — config, data directory, user skills,
  Nexus apps are all outside the packaged tree and untouched by this
  mechanism.

## 6. Sequencing

1. `scripts/_build.py`: emit + sign the full manifest as part of the build
   (no installer yet) — immediately useful as a build-integrity record.
2. Update doc + patch generation tooling (derive patch from two full builds'
   manifests; requires keeping previous full builds, e.g. in CI release
   artifacts).
3. Patch applier in the Polaris services manager with full-download
   fallback; ship behind no flag — fallback makes it safe by construction.
4. Once proven across a few real patch releases, consider removing the
   full-download default for covered bases (keep it for anything else).
