## Summary
- Add Unifi MCP deployment configuration following the same patterns as other applications in the repository
- Created `kubernetes/apps/ai/unifi-mcp/` directory structure with HelmRelease, Kustomization, and Kustomization resource
- Added proper security settings, health checks, resource management, and persistent storage using volsync

## Changes Made
- Created kubernetes/apps/ai/unifi-mcp/ directory structure
- Added HelmRelease configuration with security settings
- Included proper health checks and resource management
- Configured persistent storage using volsync
- Added route configuration for external access

## External Setup Requirements
1. Create a secret named 'unifi-mcp-api-key' in the default namespace:
   ```bash
   kubectl create secret generic unifi-mcp-api-key 
     --from-literal=api-key=<your-api-key> 
     --namespace=default
   ```

## Why
- Adding Unifi MCP as an AI/ML inference solution to the home cluster
- Following established patterns from other applications in the repository for consistency
- Provides a centralized way to manage and deploy Unifi MCP services

## Validation
- Configuration follows existing HelmRelease patterns in the repository
- Security settings match those used in other applications
- Health checks are properly configured for monitoring

## Configuration Notes
- The deployment uses the same patterns as other applications in the repo
- Security context is properly configured with read-only root filesystem
- Health checks are implemented for liveness, readiness, and startup
- Resources are limited to prevent overconsumption

## Documentation Update
Updated AGENTS.md with information about agent capabilities and PR creation guidelines.