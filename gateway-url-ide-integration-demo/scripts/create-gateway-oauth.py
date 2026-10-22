#!/usr/bin/env python3
"""
Create an AgentCore Gateway with CUSTOM_JWT auth.
Adds Lambda MCP targets (products, orders, customers, jira).
Outputs the gateway URL.

This is the OAuth/JWT path — developers log in with their identity via the
browser (no local proxy, no IAM keys on the laptop).

Supports two IdP modes:

  Cognito (default):
    python3 create-gateway-oauth.py \\
      --region us-east-1 \\
      --cognito-pool-id us-east-1_XXXXX \\
      --cognito-client-id YOUR_CLIENT_ID \\
      --account-id 123456789012 \\
      --prefix mcp-demo

  Entra ID (--entra flag):
    AgentCore's allowedScopes checks the "scope" claim (RFC standard).
    Entra ID access tokens use "scp" instead (Microsoft non-standard name).
    The --entra flag switches to customClaims to check "scp" directly,
    which is the only way allowedScopes-equivalent validation works with Entra.

    python3 create-gateway-oauth.py \\
      --region us-east-1 \\
      --cognito-pool-id YOUR_ENTRA_TENANT_ID \\
      --cognito-client-id YOUR_ENTRA_API_CLIENT_ID \\
      --account-id 123456789012 \\
      --prefix mcp-demo \\
      --entra \\
      --entra-vscode-client-id YOUR_VSCODE_CLIENT_ID \\
      --entra-scope access_as_user
"""
import argparse
import boto3
import json
import time
import sys


def main():
    parser = argparse.ArgumentParser(
        description="Create an AgentCore Gateway with CUSTOM_JWT auth (Cognito or Entra ID)"
    )
    parser.add_argument('--region', required=True)
    parser.add_argument('--cognito-pool-id', required=True,
                        help='Cognito User Pool ID, or Entra tenant ID when --entra is set')
    parser.add_argument('--cognito-client-id', required=True,
                        help='Cognito App Client ID, or Entra API App Registration client ID when --entra is set')
    parser.add_argument('--account-id', required=True)
    parser.add_argument('--prefix', default='mcp-demo')

    # Entra ID specific flags
    parser.add_argument('--entra', action='store_true',
                        help='Use Entra ID (Azure AD) mode. Switches from allowedScopes to '
                             'customClaims on "scp" claim — required because Entra uses "scp" '
                             'instead of the RFC-standard "scope" claim name that AgentCore checks.')
    parser.add_argument('--entra-vscode-client-id',
                        help='Entra client ID for the VS Code / MCP client app (azp claim). '
                             'Required when --entra is set.')
    parser.add_argument('--entra-scope', default='access_as_user',
                        help='Scope name to check in the "scp" claim (default: access_as_user). '
                             'Only used when --entra is set.')

    args = parser.parse_args()

    if args.entra and not args.entra_vscode_client_id:
        print("Error: --entra-vscode-client-id is required when --entra is set", file=sys.stderr)
        sys.exit(1)

    client = boto3.client('bedrock-agentcore-control', region_name=args.region)
    iam = boto3.client('iam')

    gateway_name = f"{args.prefix}-gateway-jwt"

    # Build issuer URL
    if args.entra:
        # Entra ID OIDC issuer — cognito-pool-id is used as the tenant ID
        issuer = f"https://login.microsoftonline.com/{args.cognito_pool_id}/v2.0"
    else:
        # Cognito OIDC issuer
        issuer = f"https://cognito-idp.{args.region}.amazonaws.com/{args.cognito_pool_id}"

    discovery_url = issuer + "/.well-known/openid-configuration"

    # ── Check if gateway already exists ──
    existing = client.list_gateways()
    for gw in existing.get('items', existing.get('gateways', [])):
        if gw.get('name') == gateway_name:
            url = gw.get('gatewayUrl', gw.get('url', ''))
            print(url, end='')
            return

    # ── Create gateway execution role ──
    role_name = f"{args.prefix}-gateway-role"
    trust = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
            "Action": "sts:AssumeRole"
        }]
    })
    try:
        role_resp = iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=trust,
            Description="AgentCore Gateway role for MCP demo"
        )
        role_arn = role_resp['Role']['Arn']
        policy_doc = json.dumps({
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["lambda:InvokeFunction"],
                    "Resource": f"arn:aws:lambda:{args.region}:{args.account_id}:function:{args.prefix}-*"
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "bedrock-agentcore:EvaluatePolicy",
                        "bedrock-agentcore:AuthorizeAction",
                        "bedrock-agentcore:GetPolicyEngine",
                        "bedrock-agentcore:PartiallyAuthorizeActions"
                    ],
                    "Resource": "*"
                }
            ]
        })
        iam.put_role_policy(RoleName=role_name, PolicyName='GatewayAccess', PolicyDocument=policy_doc)
        time.sleep(10)  # Wait for IAM propagation
    except iam.exceptions.EntityAlreadyExistsException:
        role_arn = f"arn:aws:iam::{args.account_id}:role/{role_name}"

    # ── Build authorizer configuration ──
    if args.entra:
        # Entra ID path: use customClaims to check the "scp" claim directly.
        #
        # WHY: AgentCore's allowedScopes checks the "scope" claim (RFC 6749 standard).
        # Entra ID access tokens carry delegated permissions in "scp" (Microsoft non-standard).
        # These are different claim names — allowedScopes silently fails with Entra tokens
        # because it never finds a "scope" claim to compare against. customClaims with
        # inboundTokenClaimName="scp" is the correct workaround.
        #
        # allowedAudience = the API App Registration client ID (matches "aud" in Entra token)
        # allowedClients  = the VS Code / requester App Registration client ID (matches "azp")
        authorizer_config = {
            'customJWTAuthorizer': {
                'discoveryUrl': discovery_url,
                'allowedAudience': [args.cognito_client_id],
                'allowedClients': [args.entra_vscode_client_id],
                'customClaims': [
                    {
                        'inboundTokenClaimName': 'scp',
                        'inboundTokenClaimValueType': 'STRING',
                        'authorizingClaimMatchValue': {
                            'claimMatchValue': {
                                'matchValueString': args.entra_scope
                            },
                            'claimMatchOperator': 'CONTAINS'
                        }
                    }
                ]
            }
        }
        print(f"Using Entra ID mode: discoveryUrl={discovery_url}, scp={args.entra_scope}",
              file=sys.stderr)
    else:
        # Cognito path: standard allowedAudience + allowedClients
        authorizer_config = {
            'customJWTAuthorizer': {
                'discoveryUrl': discovery_url,
                'allowedAudience': [args.cognito_client_id],
                'allowedClients': [args.cognito_client_id]
            }
        }

    # ── Create gateway ──
    resp = client.create_gateway(
        name=gateway_name,
        description="MCP Gateway with OAuth/JWT auth and Cedar RBAC — no local proxy needed",
        roleArn=role_arn,
        protocolType='MCP',
        protocolConfiguration={'mcp': {'supportedVersions': ['2025-11-25']}},
        authorizerType='CUSTOM_JWT',
        authorizerConfiguration=authorizer_config
    )
    gateway_id = resp['gatewayId']

    # Wait for gateway to be READY
    for _ in range(30):
        gw = client.get_gateway(gatewayIdentifier=gateway_id)
        if gw.get('status') == 'READY':
            break
        time.sleep(5)

    gateway_url = gw.get('gatewayUrl',
                          f"https://{gateway_id}.gateway.bedrock-agentcore.{args.region}.amazonaws.com/mcp")

    # ── Add Lambda targets ──
    targets = [
        (f"{args.prefix}-products-mcp",  "products-mcp",  "Product catalog tools"),
        (f"{args.prefix}-orders-mcp",    "orders-mcp",    "Order management tools"),
        (f"{args.prefix}-ecommerce-mcp", "customers-mcp", "Customer data tools"),
        (f"{args.prefix}-jira-mcp",      "jira-mcp",      "Jira ticket tools"),
    ]
    for lambda_name, target_name, desc in targets:
        try:
            client.create_gateway_target(
                gatewayIdentifier=gateway_id,
                name=target_name,
                description=desc,
                credentialProviderConfigurations=[
                    {'credentialProviderType': 'GATEWAY_IAM_ROLE'}
                ],
                targetConfiguration={
                    'mcp': {
                        'mcpServer': {
                            'endpoint': f"arn:aws:lambda:{args.region}:{args.account_id}:function:{lambda_name}"
                        }
                    }
                }
            )
        except Exception as e:
            if 'already exists' not in str(e).lower():
                print(f"Warning: Could not add target {target_name}: {e}", file=sys.stderr)

    print(gateway_url, end='')


if __name__ == '__main__':
    main()
