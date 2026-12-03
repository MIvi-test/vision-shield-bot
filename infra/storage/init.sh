set -eu
export MC_CONFIG_DIR=/tmp/mc
mc alias set local http://minio:9000 pipeline-admin "$MINIO_ROOT_PASSWORD" >/dev/null
for bucket in quarantine sanitized; do
    mc mb --ignore-existing "local/$bucket"
    mc anonymous set none "local/$bucket"
done
for role in fetch media cv api publisher; do
    variable=$(echo "MINIO_${role}_PASSWORD" | tr '[:lower:]' '[:upper:]')
    password=$(printenv "$variable")
    mc admin policy create local "$role" "/storage/$role.json"
    mc admin user add local "pipeline-$role" "$password" >/dev/null
    # Reapplying an existing attachment may return an error. Verify the mapping.
    mc admin policy attach local "$role" --user "pipeline-$role" ||
        mc admin user info local "pipeline-$role" | grep -Eq "^PolicyName:[[:space:]]*$role$"
done
