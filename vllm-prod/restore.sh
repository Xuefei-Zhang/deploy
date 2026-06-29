#!/usr/bin/env bash
# Restore the vLLM prod environment from lock file.
# Use this when the venv is corrupted or packages drift.
set -eu

PROJ="$HOME/deploy/vllm-prod"
VENV="$PROJ/.venv"

echo "=== Restore vLLM-prod environment ==="

# Remove corrupted venv
if [ -d "$VENV" ]; then
    echo "Removing existing venv..."
    rm -rf "$VENV"
fi

# Create fresh venv with uv
echo "Creating venv (Python 3.12)..."
uv venv "$VENV" --python 3.12

# Install from lock file (no resolution, exact versions)
echo "Installing locked packages..."
uv pip install --python "$VENV/bin/python" -r "$PROJ/requirements.lock"

# Verify
source "$VENV/bin/activate"
echo ""
echo "vLLM : $(python -c 'import vllm; print(vllm.__version__)')"
echo "torch: $(python -c 'import torch; print(torch.__version__)')"

if python -c "import flash_attn" 2>/dev/null; then
    echo "ERROR: flash-attn ended up in the restored env! Uninstall it:"
    echo "  uv pip uninstall --python $VENV/bin/python flash-attn"
    exit 1
fi

echo ""
echo "Restore complete. Run: vllm_fp8 start"
