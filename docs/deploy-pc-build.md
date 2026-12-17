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

## One live test

Use the approved private operator package with freshly bound candidate and
recovery inputs. Complete its baseline checks and admission steps first. In
the operator's Bash session, set `output` to that package's bound directory
and `source` to the reviewed release checkout. Set `FW_REGISTRY_REPO` to
`<private-registry-host>/docker-local/frankenweb` to match the host pull.
Set `FW_REGISTRY_USER` to the registry user and
`FW_REGISTRY_TOKEN_REF` to the scoped token's `op://` reference. Export those
three settings and set `BUILDKIT_HOST` to the local rootless BuildKit socket.
Run BuildKit with `--oci-max-parallelism "$(nproc)"`. Use a candidate revision
with a free local image tag and a generation distinct from both saved pointers.

1. **Build and push on the PC.** From the checkout containing the script, run
   the following in Bash. The two `real` lines in the PC build log give build
   (including export) and push times.

   ```bash
   revision=$(git -C "$source" rev-parse HEAD)
   digest=$(deploy/build-release-image.sh "$revision" 2>pc-build.log)
   ```

2. **Pull and stage.** Run this pipeline once with Bash `pipefail` enabled.
   The package sends the auth JSON via WinRM stdin, and Debian pulls by digest
   and verifies the image ID and revision label before stopping the old pair.
   Record the `pull_seconds` value.

   ```bash
   tooling="$output/tooling/tools/frankenweb"
   op read --no-newline "$FW_REGISTRY_TOKEN_REF" |
       jq -eRs --arg host "${FW_REGISTRY_REPO%%/*}" --arg user "$FW_REGISTRY_USER" \
           'select(length > 0) | {auths:{($host):{auth:(($user + ":" + .) | @base64)}}}' |
       bash "$tooling/deploy.sh" --source "$source" --image-digest "$digest"
   ```

3. **Switch and verify.** Require `ready stage` before forwarding. Run the
   receipt verifier and both authenticated health checks in the existing
   managed environment. Time downtime from the last successful authenticated
   baseline probe to the first successful candidate probe on the production
   path. Record the probe cadence with the measured bound.

   ```bash
   bash "$tooling/ws.sh" ps "$output/relay/forward.ps1"
   bash "$tooling/ws.sh" wsl "$output/verify"
   uv run --offline --no-project --no-python-downloads python -I -B "$output/relay/check.py"
   uv run --offline --no-project --no-python-downloads python -I -B "$output/relay/check.py" --production-endpoint
   ```

For a failed or ambiguous stage, follow the package's observation and
recovery procedure. Its after-stop recovery command when both original IDs
remain is `bash "$tooling/ws.sh" wsl "$output/restore-after-stop"`. Once the
old backend is ready, the clean reverse relay swap is
`bash "$tooling/ws.sh" ps "$output/relay/rollback.ps1"`. Verify both paths
with `check-baseline.py`.

## Handoff

`deploy/build-release-image.sh` builds a committed tree and prints the
published digest. `tests/test_deploy_pc_build.py` checks the archived inputs,
revision label argument and credential-helper handoff. The private working
copy contains the `router-host.sh`, `router.py` and `ws.py` changes. The
existing Containerfile built and pushed to a loopback registry. A readback
matched the printed digest and revision label. Before
the live test, provision the scoped token, bind a new release and refresh the
private package manifest and generated inputs. Live pull and switch remain
unverified.
