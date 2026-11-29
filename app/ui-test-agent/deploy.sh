#!/bin/bash
# UI Test Agent — Deployment Script
# Version: 0.1.1
# Prerequisites: npm install -g @aws/agentcore, AWS credentials configured, python3

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
AGENT_NAME="ui-test-agent"
TARGETS_FILE="$PROJECT_ROOT/agentcore/aws-targets.json"
VERSION=$(cat "$PROJECT_ROOT/VERSION" 2>/dev/null || echo "unknown")

# The region comes from agentcore/aws-targets.json: agentcore/cdk/bin/cdk.ts builds each stack's env from it.
# deploy_harness.py's reader is the only parser of that file (one region for every target, or a refusal).
REGION=$(python3 -B -I -c '
import sys
sys.path.insert(0, sys.argv[1])
from deploy_harness import BadInput, target_region
try:
    print(target_region(sys.argv[2]))
except BadInput as e:
    sys.exit(str(e))
' "$SCRIPT_DIR" "$TARGETS_FILE") || {
  echo "❌ Cannot read the deploy region from agentcore/aws-targets.json (see the error above)." >&2
  exit 1
}

# An AWS_REGION or AWS_DEFAULT_REGION that names another region would make this banner, and possibly the CLI's own
# SDK calls, disagree with the stacks. Refuse rather than guess which one wins.
for VAR in AWS_REGION AWS_DEFAULT_REGION; do
  VALUE="${!VAR:-}"
  if [ -n "$VALUE" ] && [ "$VALUE" != "$REGION" ]; then
    echo "❌ $VAR=$VALUE, but agentcore/aws-targets.json deploys to $REGION." >&2
    echo "   Unset $VAR (or set it to $REGION), or change the region in agentcore/aws-targets.json." >&2
    exit 1
  fi
done
export AWS_REGION="$REGION"

echo "🚀 UI Test Agent Deployment v${VERSION}"
echo "   Agent:  $AGENT_NAME"
echo "   Region: $REGION"
echo ""

# Navigate to project root
cd "$PROJECT_ROOT"

# Create project if not exists
if [ ! -f "agentcore/agentcore.json" ]; then
  echo "📦 Creating AgentCore project..."
  agentcore create --name "$AGENT_NAME" --model-provider bedrock
else
  echo "📦 Project already exists, updating..."
fi

# Deploy (agentcore CLI handles idempotent tool/resource creation from harness.json)
echo "☁️  Deploying to AWS ($REGION)..."
agentcore deploy

echo ""
echo "✅ Deployment complete! (v${VERSION})"
echo ""
echo "Usage:"
echo "  # Interactive testing"
echo "  agentcore dev"
echo ""
echo "  # CLI invocation"
echo "  agentcore invoke --harness $AGENT_NAME \\"
echo "    --session-id \"\$(uuidgen)\" \\"
echo "    \"Test the login page at https://staging.example.com/login\""
echo ""
echo "  # Programmatic invocation"
echo "  python app/$AGENT_NAME/invoke.py \\"
echo "    --harness-arn <ARN> \\"
echo "    --url https://staging.example.com \\"
echo "    --test-cases 'Login with valid credentials' 'Login with invalid password'"
