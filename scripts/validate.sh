#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "${REPO_ROOT}"

errors=0

echo "=== 1. Checking SOPS encrypted files ==="
while IFS= read -r file; do
  [[ -z "${file}" || "${file}" == ".sops.yaml" ]] && continue
  if ! grep -q '^sops:' "${file}" || ! grep -q 'ENC\[' "${file}"; then
    echo "ERROR: SOPS file appears unencrypted: ${file}" >&2
    errors=$((errors + 1))
  fi
done < <(git ls-files '*.sops.yaml')

if decrypted="$(git ls-files '*.decrypted~*' '*decrypted~*')" && [[ -n "${decrypted}" ]]; then
  echo "ERROR: Decrypted temporary files are tracked in git:" >&2
  echo "${decrypted}" >&2
  errors=$((errors + 1))
fi
echo "SOPS check complete."

echo "=== 2. Checking paired OCIRepository chart version parity ==="
check_oci_pair() {
  local label="$1"
  local file_a="$2"
  local file_b="$3"
  local tag_a tag_b

  tag_a="$(yq eval 'select(.kind == "OCIRepository") | .spec.ref.tag' "${file_a}")"
  tag_b="$(yq eval 'select(.kind == "OCIRepository") | .spec.ref.tag' "${file_b}")"

  if [[ -z "${tag_a}" || -z "${tag_b}" || "${tag_a}" != "${tag_b}" ]]; then
    echo "ERROR: ${label} OCIRepository tag mismatch: ${file_a} (${tag_a:-missing}) != ${file_b} (${tag_b:-missing})" >&2
    errors=$((errors + 1))
  else
    echo "OK: ${label} charts aligned at ${tag_a}"
  fi
}

check_oci_pair \
  "actions-runner-controller" \
  "kubernetes/apps/actions-runner-system/actions-runner-controller/operator/ocirepository.yaml" \
  "kubernetes/apps/actions-runner-system/actions-runner-controller/runners/ocirepository.yaml"

check_oci_pair \
  "rook-ceph" \
  "kubernetes/apps/rook-ceph/rook-ceph/app/helmrelease.yaml" \
  "kubernetes/apps/rook-ceph/rook-ceph/cluster/helmrelease.yaml"

echo "=== 3. Running kubeconform strict schema validation ==="
KUBECONFORM_CACHE_DIR="${KUBECONFORM_CACHE_DIR:-${HOME}/.cache/kubeconform}"
mkdir -p "${KUBECONFORM_CACHE_DIR}"

kubeconform_input="$(
  python3 - <<'PY'
import pathlib, sys

root = pathlib.Path("kubernetes")
docs = []
for base in (root / "apps", root / "flux"):
    if not base.exists():
        continue
    for p in sorted(base.rglob("*.yaml")):
        s = p.as_posix()
        if p.name == "kustomization.yaml" or p.name.endswith(".sops.yaml"):
            continue
        if "/resources/" in s or "/configmaps/" in s:
            continue
        text = p.read_text()
        text = text.replace("${SECRET_DOMAIN}", "example.com")
        docs.append(f"# source: {s}\n{text}")

sys.stdout.write("\n---\n".join(docs))
PY
)"

if ! printf '%s' "${kubeconform_input}" | kubeconform \
  -strict \
  -ignore-missing-schemas \
  -cache "${KUBECONFORM_CACHE_DIR}" \
  -schema-location default \
  -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
  -schema-location 'https://kubernetes-schemas.pages.dev/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
  -summary; then
  errors=$((errors + 1))
fi

echo "=== 4. Checking for destructive HelmRelease uninstall remediation ==="
while IFS= read -r file; do
  [[ -z "${file}" ]] && continue
  echo "ERROR: ${file} sets 'strategy: uninstall' (use cluster-wide RemediateOnFailure rollback instead)" >&2
  errors=$((errors + 1))
done < <(grep -rln 'strategy: uninstall' kubernetes/apps || true)
echo "HelmRelease remediation check complete."

echo "=== 5. Checking readOnlyRootFilesystem manifests have a /tmp mount ==="
while IFS= read -r file; do
  [[ -z "${file}" ]] && continue
  if ! grep -qE '^\s+(tmp:|mountPath:\s*/tmp)' "${file}"; then
    echo "ERROR: ${file} sets readOnlyRootFilesystem: true without a writable /tmp mount" >&2
    errors=$((errors + 1))
  fi
done < <(grep -rlnE '^\s*readOnlyRootFilesystem:\s*true' kubernetes/apps || true)
echo "readOnlyRootFilesystem /tmp check complete."

if [[ "${errors}" -gt 0 ]]; then
  echo "Validation failed with ${errors} error(s)." >&2
  exit 1
fi

echo "All cluster validations passed."
