# Security Policy

## Reporting a vulnerability

**Report security problems privately.** Use [GitHub Security Advisories](https://github.com/hank-ai/hankpdf/security/advisories/new). Do not open a public issue for a security report.

We will acknowledge the report within 72 hours. We aim to make a triage decision within a week. We prefer coordinated disclosure.

## Scope

HankPDF processes PDF files on the local machine. The compression engine does not send documents over the network.

Report problems that cause any of these results.

1. A document causes a parser to corrupt memory or run code.
2. Verification passes an output that silently loses content.
3. A process reads or writes files outside the intended input, temporary or output locations.

A job that stops at a configured resource limit is expected behavior. Report defects in obsolete dependencies to their maintainers.

## Operational assumptions

- Use an output directory that only the running user can modify.
- Keep the source file. Page selection and compression can retain hidden content. Do not use them for redaction.
- **A rewritten encrypted document has no output encryption.** Restrict access to the output and its report.
- Use `--password-file` or `HANKPDF_PASSWORD` for a password. The CLI does not accept a password value on the command line. The application cannot guarantee that it erases all copies from memory.

## Release integrity

- The PyPI workflow uses trusted publishing when a maintainer publishes a GitHub release.
- The Docker workflow signs the GHCR image digest with cosign and publishes build provenance and an SPDX software bill of materials. See [image verification](docker/README.md#verifying-the-image).
- The Windows workflow publishes a SHA-256 file for the jbig2enc binary archive and another for the installer. Use the installer from the tagged release.

See the [threat model](docs/THREAT_MODEL.md) for the workflow controls and the [troubleshooting guide](docs/TROUBLESHOOTING.md) for local diagnostics.

## Dependency policy

- Use permissively licensed dependencies in the product. The project also accepts MPL-2.0.
- The runtime checks minimum versions for libqpdf (11.6.3), OpenJPEG (2.5.4) and Tesseract (5.0.0). See [native dependencies](docs/NATIVE_DEPS.md) for details.
- Dependabot proposes updates. Review the code and the test results before merging changes.

## Processing controls

- The default configuration isolates the structure probe and page rendering in child processes. Some document operations run in the parent. Check the report for warnings about unavailable controls.
- The Docker image uses a non-root account. Configure container isolation and resource limits on the host.
- HankPDF encodes bitonal masks with lossless generic JBIG2 regions. Pillow applies a pixel limit to decoded images.
- To rewrite a signed PDF, grant explicit permission with `--allow-signed-invalidation`. Certified PDFs have a separate `--allow-certified-invalidation` option.
