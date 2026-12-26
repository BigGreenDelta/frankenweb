# Build and publish a release image

Run [`deploy/build-release-image.sh REVISION`](../deploy/build-release-image.sh)
with `FW_REGISTRY_REPO` set to the target registry and repository. For any
registry other than `127.0.0.1:PORT`, also set `FW_REGISTRY_USER` and
`FW_REGISTRY_TOKEN_REF` to the registry username and a 1Password reference
for the token.

The script needs `git`, `tar`, `buildctl` and `crane` on `PATH` and a running
BuildKit daemon (set `BUILDKIT_HOST` if it is not on the default socket).
Authenticated pushes also need `jq` and `op` on `PATH`.

The script archives the specified commit, builds a `linux/amd64` image with
BuildKit using [`deploy/Containerfile`](../deploy/Containerfile), and pushes
it with Crane. It tags the image with the commit ID and prints the published
`sha256:` digest to standard output.

Deployment runs outside this repository. Run the image by its exact digest
and check its health. If the check fails, restore the previous image.
