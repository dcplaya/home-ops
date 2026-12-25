# Home Operations Agents

This document describes the capabilities and usage of the AI agents that can be used for managing this home operations repository.

## GitHub CLI (gh) Agent Capabilities

The agent has access to the GitHub CLI (`gh`) and can perform the following operations:

### Pull Request Management
- **View existing PRs**: `gh pr list`, `gh pr view <number>`
- **Create new PRs**: `gh pr create` with detailed descriptions
- **Manage PRs**: Review, comment, close, merge PRs
- **Branch operations**: Create, switch, and manage branches

### Example Usage
```bash
# Create a detailed pull request
gh pr create \
  --title "Add Unifi MCP deployment" \
  --body "This PR adds the Unifi MCP deployment configuration following the same patterns as other applications in the repository. Includes proper security settings, health checks, resource management, and persistent storage." \
  --head feat/unifi-mcp \
  --base main
```

## Branching Strategy

All agent-created branches are to be based on the `main` branch unless explicitly instructed otherwise. This ensures:
- Consistency with the current stable state of the repository
- Proper integration with existing changes and updates
- Clean separation between feature work and base code

## Agent PR Creation Best Practices

When creating PRs, the agent follows these guidelines:

### PR Description Template
- **Title**: Clear, descriptive title that explains what's changed
- **Body**: Detailed explanation of:
  - What was added/changed
  - Why the change was necessary
  - Any external setup requirements
  - Configuration needed outside of GitOps

### Example PR Description for Unifi MCP
```
## Add Unifi MCP Deployment

This PR adds the Unifi MCP deployment configuration following the same patterns as other applications in the repository.

### Changes Made
- Created `kubernetes/apps/ai/unifi-mcp/` directory structure
- Added HelmRelease configuration with security settings
- Included proper health checks and resource management
- Configured persistent storage using volsync
- Added route configuration for external access

### External Setup Requirements
1. Create a secret named `unifi-mcp-api-key` in the default namespace:
   ```bash
   kubectl create secret generic unifi-mcp-api-key \
     --from-literal=api-key=<your-api-key> \
     --namespace=default
   ```

### Configuration Notes
- The deployment uses the same patterns as other applications in the repo
- Security context is properly configured with read-only root filesystem
- Health checks are implemented for liveness, readiness, and startup
- Resources are limited to prevent overconsumption
```

## Secret Management

The repository uses 1Password and External Secrets for managing secrets. Agents should create deployments that:
- Reference secrets through ExternalSecret resources
- Use proper secret naming conventions
- Follow the established patterns in the repository for secret management

### Example ExternalSecret Usage
```yaml
apiVersion: external-secrets.io/v1beta1
kind: ExternalSecret
metadata:
  name: unifi-mcp-api-key
spec:
  secretStoreRef:
    name: onedr0p-1password
    kind: ClusterSecretStore
  target:
    name: unifi-mcp-api-key
  data:
  - secretKey: api-key
    remoteRef:
      key: Unifi MCP/API Key
```

## Available Tools and Commands

The agent has access to:
- `gh` CLI for GitHub operations
- Standard shell commands (`ls`, `find`, `cat`, etc.)
- File editing capabilities via editor tool
- Git operations for repository management

## Security Considerations

When creating PRs or making changes, the agent follows security best practices:
- All changes are made in separate feature branches
- No direct access to secrets or credentials
- Changes are reviewed before being pushed
- PRs include clear descriptions of what's changed and why