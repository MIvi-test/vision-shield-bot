set -eu
: "${MINIO_ROOT_PASSWORD:?Set MINIO_ROOT_PASSWORD}"
: "${MINIO_FETCH_PASSWORD:?Set MINIO_FETCH_PASSWORD}"
: "${MINIO_MEDIA_PASSWORD:?Set MINIO_MEDIA_PASSWORD}"
: "${MINIO_CV_PASSWORD:?Set MINIO_CV_PASSWORD}"
: "${MINIO_API_PASSWORD:?Set MINIO_API_PASSWORD}"
: "${MINIO_PUBLISHER_PASSWORD:?Set MINIO_PUBLISHER_PASSWORD}"

export MC_CONFIG_DIR=/tmp/mc
mc alias set local http://minio:9000 pipeline-admin "$MINIO_ROOT_PASSWORD" >/dev/null
for bucket in quarantine sanitized; do
    mc mb --ignore-existing "local/$bucket"
    mc anonymous set none "local/$bucket"
done
roles="fetch media cv api publisher"
if [ -n "${MINIO_GC_PASSWORD:-}" ]; then roles="$roles gc"; fi
for role in $roles; do
    variable=$(echo "MINIO_${role}_PASSWORD" | tr '[:lower:]' '[:upper:]')
    password=$(printenv "$variable")
    mc admin policy create local "$role" "/storage/$role.json"
    mc admin user add local "pipeline-$role" "$password" >/dev/null
    # Reapplying an existing attachment may return an error. Verify the mapping.
    mc admin policy attach local "$role" --user "pipeline-$role" ||
        mc admin user info local "pipeline-$role" | grep -Eq "^PolicyName:[[:space:]]*$role$"
done
