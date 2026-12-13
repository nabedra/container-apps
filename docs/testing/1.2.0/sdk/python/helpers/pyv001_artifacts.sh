#!/usr/bin/env bash
# Build and install the Python SDK twice per supported interpreter, without network access.
set -euo pipefail

if [[ $# != 6 ]]; then
    printf 'Usage: %s BUILD_PYTHON WHEELHOUSE WORK ENDPOINT KEY_FILE FIXTURE_IMAGE\n' "$0" >&2
    exit 2
fi

build_python=$1
wheelhouse=$2
work=$3
endpoint=$4
key_file=$5
image=$6
helpers=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$helpers/../../../../../.." && pwd)
mkdir -p "$work"
work=$(cd "$work" && pwd)
mkdir "$work/source" "$work/rebuilt-source"
cp -r "$root/sdk/python/src" "$work/source"
cp "$root/sdk/python/pyproject.toml" "$root/sdk/python/README.md" "$work/source"
cd "$work"

export PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1
unset PYTHONPATH
"$build_python" -m build --version
if [[ -n ${PYV001_FINAL_DIST:-} ]]; then
    # Use prebuilt release artifacts instead of building from the source copy.
    mkdir "$work/dist"
    cp "$PYV001_FINAL_DIST"/*.whl "$PYV001_FINAL_DIST"/*.tar.gz "$work/dist"
    : >"$work/build.log"
else
    "$build_python" -m build --no-isolation --sdist --wheel --outdir "$work/dist" source >"$work/build.log" 2>&1
fi
wheel=(dist/*.whl)
sdist=(dist/*.tar.gz)
tar -xzf "${sdist[0]}" -C rebuilt-source
"$build_python" -m build --no-isolation --wheel --outdir "$work/rebuilt" rebuilt-source/nabedra_container_apps-1.2.0 \
    >"$work/rebuild.log" 2>&1
rebuilt=(rebuilt/*.whl)
"$build_python" -I "$helpers/pyv001_inventory.py" archives "${wheel[0]}" "${sdist[0]}" "${rebuilt[0]}"

failed=0
for version in 3.11 3.12 3.13 3.14; do
    for artifact in wheel sdist; do
        environment="$work/venvs/$version/$artifact"
        python"$version" -m venv --without-pip "$environment"
        python="$environment/bin/python"
        case "$artifact" in
            wheel) input="${wheel[0]}" ;;
            sdist)
                "$build_python" -m pip --python "$python" install --find-links "$wheelhouse" setuptools wheel \
                    >"$environment/preinstall.log" 2>&1
                input="${sdist[0]}"
                ;;
        esac
        "$build_python" -m pip --python "$python" install --no-deps --no-build-isolation "$input" \
            >"$environment/install.log" 2>&1
        "$python" -I "$helpers/pyv001_inventory.py" installed "$artifact" --endpoint "$endpoint" \
            --key-file "$key_file" --image "$image" || failed=1
    done
done
exit "$failed"
