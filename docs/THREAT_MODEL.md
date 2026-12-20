# Threat Model

HankPDF is a local command-line tool: PDF in, compressed PDF out. It runs on the user's machine, makes no outbound network calls during compression, and stores no persistent state beyond what the user asks for.

The threat model below inventories attack surfaces and mitigations. High level: the only real attack surface is a **hostile input PDF tripping a third-party parser**, and the mitigation is process-level sandboxing plus careful dep hygiene.

## Assets

| Asset | What we care about |
|---|---|
| User's PDF content | Integrity (no silent drift), confidentiality (no exfiltration) |
| User's host machine | Availability (not OOM'd), integrity (not RCE'd via parser) |
| Our release artifacts (PyPI wheel, GHCR image) | Provenance (users can verify we signed them) |

## Attackers

| Attacker | Capability | In-scope? |
|---|---|---|
| Hostile PDF author | Crafts malformed PDF, hopes victim runs HankPDF on it | **Yes**, primary threat |
| Malicious dependency upstream | Ships malicious code inside pdfium / Tesseract / qpdf etc. | Partial, relies on upstream CVE hygiene + pinning + OIDC provenance |
| Compromised contributor | Adds a backdoor via PR | **Yes**, CI lint + code review + no merge without green build |
| Compromised release machine | Our own build machine exfiltrates data or publishes malicious wheel | Partial, mitigated by GitHub OIDC trusted publishing (no long-lived tokens); out of scope for a self-hosted build |
| Network attacker | MitM between user and PyPI / GHCR | Partial, mitigated by TLS + PyPI / GHCR's own integrity checks |

## Attack surfaces & mitigations

### 1. Input parsing and resource limits

The default configuration runs the initial structure probe and page rendering in child processes. Native tool checks, page and pixel limits, timeouts and worker memory limits reduce the impact of malformed documents. The report includes warnings when a protection is unavailable. The worker cap is not a cap on total memory used by the calling application. For untrusted inputs, use an isolated account or container with host-level resource limits.

PDF output drops unsupported active content and records removed structures in the strip log. Page extraction and compression are not redaction. They can retain content and resources useful to render the surviving pages.

### 2. Content fidelity

Built-in quality checks can keep a page or image unchanged when an encoding changes visible detail. Enable `--verify` for a comparison against the source before accepting an output. The report distinguishes skipped, failed and passed verification. Preserve the source when archival fidelity matters.

### 3. Lossless bitonal masks

JBIG2 masks use lossless generic-region coding. `--legal-mode` is reserved and the current CLI rejects it. No output claims PDF/A conformance.

### 4. Password handling

Supply an input password through `--password-file` or `HANKPDF_PASSWORD`. Restrict access to the file or environment and the process account. Rewritten encrypted PDFs are emitted without encryption; check the report before sharing output.

### 5. Local diagnostics

The CLI uses a short hash and recognized file type in place of document filenames. A correlation ID associates structured messages with a run. The sidecar next to a file output identifies the written files and should be treated as local operational data.

### 6. Release artifact tampering

A compromised build could distribute a modified package or container.

- The release workflow uses GitHub OIDC for PyPI trusted publishing.
- The Docker workflow uses the GitHub token to push images to GHCR. It uses OIDC to sign the image digest with cosign. It also publishes build provenance and an SPDX software bill of materials.
- The Dockerfile pins the base image by digest and lists exact versions for the packages it requests from apt.
- Workflows pin actions to commit hashes. CI checks that the jbig2enc commit appears only in `.github/versions.json`.
- The Windows workflow creates SHA-256 files for the installer and the binary archive. It requests build provenance for the bundle.

### 7. Dependency changes

A dependency update can change how a reader renders a document.

- Dependabot checks uv, Docker, GitHub Actions and pre-commit for updates each month.
- CI runs the unit tests. Use the [benchmark procedure](PERFORMANCE.md) to compare rendering and compression before accepting a reader change.
- The [roadmap](ROADMAP.md) lists the weekly PDFium comparison as planned work.
- The Docker build compiles jbig2enc from a pinned source revision. See [native dependencies](NATIVE_DEPS.md) for version requirements.

### 8. Review and testing

The repository workflows define the checks for a proposed change. See [the contribution guide](../CONTRIBUTING.md) and [the private reporting instructions](../SECURITY.md) for the appropriate review path.

## Out of scope

- DoS via deliberately pathological PDFs that trip our resource caps. SIGKILL on cap exceed is working-as-designed, not a bug. User can try again with adjusted limits or accept the refusal.
- Side-channel attacks on the user's machine (power analysis, timing of CPU cache misses, etc.).
- Physical access to the user's machine.
- Vulnerabilities in the user's OS, shell, terminal emulator, or downstream tooling that consumes our output.

## Update cadence

This doc gets reviewed:
- On any new CVE in our dep chain.
- On any change to the engine pipeline that adds a new attack surface.
- Annually as a clean sweep.
