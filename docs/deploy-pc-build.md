# Build release images on the PC

## Code-only releases

The private package's `document_ready.py:generation_inputs()` hashes the
effective engine lock, the built core wheel and the document build hash. A
routine change to packaged Python code changes the wheel and can pass with the
same engine pins. A revision-only change with identical generation inputs fails
the equality guard in `router-host.sh:main()` before staging.

Supporting identical inputs requires a same-generation stage path. Verify the
computed generation as usual, skip pointer activation and verify that current
and previous retain the baseline pair. Keep the distinct-generation path for
other releases. This affects rollback assumptions and needs separate review.

## Existing release path

The production release package is maintained separately from this repository.
The package used for PR 47 archived the pinned Git source and the reviewed local
configuration. Its `deploy.sh --source` sent them to `router-host.sh`, which
built `deploy/Containerfile` in the target's Podman store and assigned
`localhost/frankenweb:<revision>`. It then installed the separate document
engine, checked the computed candidate generation, stopped the previous pair,
synced and selected the generation, recreated Web and settings, and checked
their image, revision and readiness. The existing relay switch followed
`ready stage`. The operator ran the existing receipt verifier and authenticated
health checks.

## Smallest change

- Add `deploy/build-release-image.sh` to export the reviewed Git context and
  run the existing Containerfile through rootless BuildKit. Keep the existing
  revision tag and label and export a Podman-loadable archive.
- Change the private release package's `router-host.sh` at its single
  `podman build` call. Use the staged PC image from the target Podman store,
  compare its ID with the exact image selected for the release and check its
  revision label before any stop. Keep the existing image inspection,
  generation check, receipt, health, switch and recovery code.
- Add `tests/test_deploy_pc_build.py` for the new build invocation and exact
  Git context. Keep the site-specific copy command and runbook bindings in
  the private operator package.

## Live test prerequisites and timing

- Use a newly bound release with a free revision tag and a fresh recovery
  baseline for the currently serving release. A PR 47 rebuild may produce
  a different image ID for the same tag. Loading it under that tag can change
  which image a Compose recreation resolves during recovery. The PR 47
  package also requires its candidate generation to differ from its recovery
  generation and its recovery commands are bound to the prior release.
- Select an existing approved file-copy path for the archive. The PR 47
  WinRM command runner buffers Bash as text through base64 and PowerShell.
  Using it for the previously measured 274 MB archive would turn that file
  into roughly 487 MB of encoded command input even before WinRM envelopes.
  The PC evidence qualified a local stream, with live transport and Podman
  import still unmeasured.
- Record separate wall times for build/export and for copy/import. Measure
  downtime from the last successful authenticated health probe before the
  old pair stops to the first successful probe after the relay switch,
  including the probe interval when reporting the bound.

Stage 1 stopped at design. The next step is to bind a new candidate, confirm
the existing copy path, and apply the private build substitution. The approved
package should then supply the exact stage, relay, authenticated health and
baseline recovery commands for the live run.
