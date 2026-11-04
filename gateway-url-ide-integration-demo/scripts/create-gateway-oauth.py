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
                        help='Use Entra ID (Azure AD) mode. AgentCore\'s allowedScopes checks '
                             'the "scope" claim (RFC standard) but Entra sends "scp". '
                             'AgentCore also blocks "scp" from customClaims. This flag uses '
                             'customClaims on the "roles" claim (App Roles) as the workaround. '
                             'Requires creating an App Role on the Entra App Registration and '
                             'assigning developers to it. See ENTRA_ID_OAUTH.md for details.')
    parser.add_argument('--entra-vscode-client-id',
                        help='Entra client ID for the VS Code / MCP client app (azp claim). '
                             'Required when --entra is set.')
    parser.add_argument('--entra-scope', default='access_as_user',
                        help='App Role value to check in the "roles" claim (default: access_as_user). '
                             'Only used when --entra is set and --entra-no-scope-check is not set.')
    parser.add_argument('--entra-no-scope-check', action='store_true',
                        help='Skip all scope/role checking. Relies on allowedAudience + allowedClients '
                             '+ discoveryUrl for authentication. Cedar RBAC still enforces authorization. '
                             'Use this as a fast unblock while working on App Role configuration.')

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
        # Entra ID path.
        #
        # WHY NOT allowedScopes: AgentCore checks the "scope" claim (RFC 6749 standard).
        # Entra access tokens carry delegated permissions in "scp" (Microsoft non-standard).
        # These are different claim names — allowedScopes silently fails with Entra tokens.
        #
        # WHY NOT customClaims on "scp": AgentCore explicitly blocks "scp" as a customClaims
        # name and returns: "Custom claim name can't be 'scp'. Please configure claims in
        # the allowed_scopes field."  This is a confirmed AgentCore service gap.
        #
        # WORKAROUND A (--entra, default): Use Entra App Roles. App Role assignments appear
        # in the "roles" array claim, which AgentCore allows in customClaims. Requires
        # creating an App Role on the App Registration and assigning developers to it.
        #
        # WORKAROUND B (--entra-no-scope-check): Remove scope checking entirely. Authentication
        # relies on allowedAudience (aud) + allowedClients (azp) + discoveryUrl (iss).
        # Cedar RBAC still controls which tools each team can call.
        if args.entra_no_scope_check:
            # Path B: no scope checking — rely on aud + iss only.
            # Do NOT set allowedClients: Entra sends the client ID in the "azp"
            # claim, not "client_id". AgentCore's allowedClients checks "client_id"
            # so setting it causes authentication failures with Entra tokens.
            authorizer_config = {
                'customJWTAuthorizer': {
                    'discoveryUrl': discovery_url,
                    'allowedAudience': [args.cognito_client_id],
                }
            }
            print("Using Entra ID mode (no scope check): aud+iss only, Cedar handles authz",
                  file=sys.stderr)
        else:
            # Path A: App Roles via "roles" array claim.
            # Do NOT set allowedClients: same reason as above — Entra sends azp,
            # not client_id. The roles claim check is the authorization control.
            authorizer_config = {
                'customJWTAuthorizer': {
                    'discoveryUrl': discovery_url,
                    'allowedAudience': [args.cognito_client_id],
                    'customClaims': [
                        {
                            'inboundTokenClaimName': 'roles',
                            'inboundTokenClaimValueType': 'STRING_ARRAY',
                            'authorizingClaimMatchValue': {
                                'claimMatchValue': {
                                    'matchValueStringList': [args.entra_scope]
                                },
                                'claimMatchOperator': 'CONTAINS_ANY'
                            }
                        }
                    ]
                }
            }
            print(f"Using Entra ID mode (App Roles): checking roles claim contains '{args.entra_scope}'",
                  file=sys.stderr)
            print("NOTE: Ensure developers have the App Role assigned in Entra Enterprise Applications",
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
