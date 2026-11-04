# Connecting VS Code to AgentCore Gateway using Entra ID (Azure AD)

This guide replaces the Cognito steps in OAUTH_DEMO.md with an Entra ID App Registration.
The AgentCore Gateway accepts any OIDC-compliant identity provider, so the change is
entirely on the identity side. The Cedar RBAC layer, the gateway itself, and the VS Code
configuration work identically regardless of which IdP you use.

---

## Key Lessons (read this first)

These lessons were distilled from a complete end-to-end implementation with a production
Entra ID tenant. They will save you significant troubleshooting time.

Do not conflate the API application ID (token audience), the VS Code client ID (token
requester), and the tenant ID (issuer and discovery configuration). These are three
separate values that belong in three separate places. Mixing them up causes authentication
failures that produce misleading error messages.

Do not treat delegated scope consent and App Role assignment as substitutes. The delegated
scope controls what VS Code requests during the OAuth authorization flow. The App Role is
what the gateway checks in the token's `roles` claim for authorization. Both must be
configured independently.

Do not send the direct AgentCore gateway URL to VS Code. The custom CloudFront domain and
its metadata relay are part of the OAuth discovery contract. VS Code must connect to the
custom domain, not the gateway origin directly. The Lambda@Edge relay rewrites both the
well-known metadata and the `WWW-Authenticate` Bearer challenge to advertise the custom
domain. If VS Code ever sees the raw gateway URL in a Bearer challenge it will fail.

Do not set `AllowedClients` on the AgentCore gateway when using Entra ID. Entra sends the
client ID in the `azp` claim. AgentCore's `AllowedClients` checks for a `client_id` claim.
These are different claim names and setting `AllowedClients` will cause authentication
failures even when the token is otherwise valid.

Do not use `AllowedScopes` with Entra tokens. AgentCore checks the `scope` claim. Entra
sends delegated permissions in `scp`. They are different claim names and `allowedScopes`
will always fail silently. Use `customClaims` on the `roles` claim instead.

The `insufficient_scope` error from AgentCore is a catch-all that covers many different
failure modes: metadata discovery failures, token validation failures, and claim matching
failures all produce the same message. Treat it as a starting point, not a diagnosis.

---

## Confirmed Working Configuration (summary)

This is the final configuration that was validated in production. The detailed steps
for each component follow in the sections below.

**Client flow:** VS Code with Authorization Code + PKCE using the signed-in user's
delegated session. No local proxy required.

**Custom domain:** A CloudFront distribution with a Lambda@Edge function that relays
protected-resource metadata, rewrites the `resource` field and `scopes_supported` to
use the custom domain, and rewrites `WWW-Authenticate` Bearer challenges to advertise
the custom domain scope and `resource_metadata` URL.

**Entra App Registration:**
- Configured as an API registration with the custom MCP resource URI as the Application ID URI
- A delegated `access_as_user` scope exposed on the API
- The VS Code public client preauthorized for that scope
- Configured to issue v2 tokens (tenant-specific v2 issuer)
- An App Role with the same name assigned to developer users or groups

**AgentCore gateway authorizer (`CUSTOM_JWT`):**
- `discoveryUrl`: tenant-specific v2 OIDC discovery URL
- `allowedAudience`: the API App Registration client ID (matches `aud` claim)
- `allowedClients`: NOT configured (Entra sends client ID in `azp`, not `client_id`)
- `allowedScopes`: NOT configured (Entra sends scopes in `scp`, not `scope`)
- `customClaims`: checks the `roles` claim as `STRING_ARRAY` with `CONTAINS_ANY`

---

## How it works

VS Code triggers a browser-based Authorization Code + PKCE login when a developer first
connects to the gateway. The browser opens, the developer signs in with their corporate
Entra credentials, and VS Code receives a short-lived JWT. Every subsequent MCP tool call
carries that JWT. AgentCore validates the JWT against your Entra issuer URL and Cedar
evaluates the team claim inside the token to allow or deny each tool.

No credentials are stored on the developer laptop. No local proxy is needed.

---

## Prerequisites

You need an AWS account with AgentCore access, the AWS CLI configured with admin
credentials, Python 3.9+, and an Azure tenant where you can create App Registrations.
The base IAM deploy (deploy.sh) should be working before you start this guide.

---

## Step 1: Create the Entra App Registration

Open the Azure portal and go to Microsoft Entra ID > App registrations > New registration.

Set the name to something descriptive such as "AgentCore MCP Gateway".

Under "Supported account types" select the option that matches your organisation
(typically "Accounts in this organizational directory only").

Under "Redirect URI" select "Public client / native (mobile and desktop)" from the
platform dropdown and add these three URIs:

```
http://127.0.0.1:33418
http://localhost:33418
vscode://vscode.github-authentication/did-authenticate
```

These are the exact URIs VS Code uses during its OAuth flow. If even one is missing,
VS Code will receive a redirect mismatch error after the user signs in.

Click Register and note the Application (client) ID and the Directory (tenant) ID.
You will need both values in later steps.

---

## Step 2: Expose a team claim in the token

AgentCore Cedar policies read a claim named "team" from the access token. You need to
inject this into every token.

**Option A: Use an optional claims mapping (recommended for most deployments)**

In the App Registration go to Token configuration > Add optional claim > Access token.
Add the "groups" claim. This includes the user's Entra group IDs in the token.

Then update your Cedar policies to match against the group GUIDs instead of plain team
names. The Cedar syntax stays the same, only the values change:

```cedar
permit(
    principal,
    action == AgentCore::Action::"products-mcp___list_products",
    resource == AgentCore::Gateway::"YOUR_GATEWAY_ARN"
)
when {
    principal.hasTag("groups") &&
    principal.getTag("groups") contains "ENTRA_GROUP_GUID_FOR_ENGINEERING"
};
```

**Option B: Use a custom claims mapping policy (Entra P1 or P2 licence required)**

In the Entra portal go to Enterprise Applications > your app > Single sign-on >
Attributes and Claims. Add a new claim named "team" mapped to a user attribute such as
department or a custom extension attribute. This gives you a clean string value that
matches the existing Cedar policies without modification.

**Option C: Use a Workforce Pool in IAM Identity Center**

If your organisation already federates Entra into AWS IAM Identity Center you can
pass the team attribute through the SAML assertion and then project it into the JWT
via a custom attribute mapping. Contact your identity team for the exact attribute name.

---

## Step 3: Configure the gateway with your Entra issuer

Your Entra OIDC issuer URL follows this pattern:

```
https://login.microsoftonline.com/YOUR_TENANT_ID/v2.0
```

Pass this URL to create-gateway-oauth.py instead of the Cognito issuer:

```bash
python3 scripts/create-gateway-oauth.py \
  --region us-east-1 \
  --cognito-pool-id  NOT_USED_PASS_ANY_VALUE \
  --cognito-client-id YOUR_ENTRA_CLIENT_ID \
  --account-id       YOUR_AWS_ACCOUNT_ID \
  --prefix           mcp-demo
```

The script uses the --cognito-pool-id value only to construct the issuer URL when
creating the gateway. Because you are supplying an external IdP, edit the script and
replace the issuer construction line:

```python
# Original Cognito line (replace this):
cognito_issuer = f"https://cognito-idp.{args.region}.amazonaws.com/{args.cognito_pool_id}"

# Replace with your Entra issuer:
cognito_issuer = f"https://login.microsoftonline.com/{args.cognito_pool_id}/v2.0"
```

Now pass your Entra tenant ID as --cognito-pool-id and your Entra client ID as
--cognito-client-id. The gateway will validate every inbound JWT against the Entra
OIDC discovery document automatically.

---

## Connecting VS Code to the Gateway with Entra ID

There are two supported paths. Choose whichever fits your environment.

---

### Option A: Cloud-hosted metadata relay (recommended — zero per-developer setup)

The AgentCore gateway's `/.well-known/oauth-protected-resource` response contains a `resource`
field that causes Entra v2.0 to reject token requests with `AADSTS9010010`. This relay is a
CloudFront distribution with a Lambda@Edge function that strips that field before VS Code sees it.
Developers point `mcp.json` at the CloudFront URL. All authentication and tool calls go to the
real gateway unchanged.

**Deploy the relay (one-time, ~3 minutes):**

```bash
aws cloudformation deploy \
  --template-file infrastructure/cloudformation/oauth-metadata-relay-stack.yaml \
  --stack-name agentcore-oauth-relay \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
    GatewayUrl=https://YOUR_GATEWAY_ID.gateway.bedrock-agentcore.YOUR_REGION.amazonaws.com/mcp
```

Note: the template creates a Lambda@Edge function. Lambda@Edge functions must be deployed
in `us-east-1` regardless of where your gateway runs.

```bash
aws cloudformation deploy \
  --region us-east-1 \
  --template-file infrastructure/cloudformation/oauth-metadata-relay-stack.yaml \
  --stack-name agentcore-oauth-relay \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
    GatewayUrl=https://YOUR_GATEWAY_ID.gateway.bedrock-agentcore.YOUR_REGION.amazonaws.com/mcp
```

**Get the relay URL:**

```bash
aws cloudformation describe-stacks \
  --stack-name agentcore-oauth-relay \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`RelayUrl`].OutputValue' \
  --output text
```

**Configure mcp.json to use the relay URL:**

```json
{
  "servers": {
    "mcp-gateway": {
      "url": "https://YOUR_CLOUDFRONT_DOMAIN.cloudfront.net",
      "authorization": {
        "type": "oauth",
        "clientId": "YOUR_ENTRA_CLIENT_ID",
        "authorizationEndpoint": "https://login.microsoftonline.com/YOUR_TENANT_ID/oauth2/v2.0/authorize",
        "tokenEndpoint": "https://login.microsoftonline.com/YOUR_TENANT_ID/oauth2/v2.0/token",
        "scopes": ["api://YOUR_ENTRA_CLIENT_ID/.default"],
        "redirectUri": "http://127.0.0.1:33418"
      }
    }
  }
}
```

Replace `YOUR_CLOUDFRONT_DOMAIN` with the value from the stack output. The gateway URL
stays hidden — developers never need to know it.

---

### Option B: File an AWS support case to fix the gateway

The correct long-term fix is for AWS to remove or stop advertising the `resource` field in
the AgentCore gateway's `/.well-known/oauth-protected-resource` response. That field is not
required by the MCP specification and breaks Entra ID v2.0 compatibility for all customers
using standard VS Code OAuth.

File a support case with the following information:

**Service:** Amazon Bedrock AgentCore

**Subject:** AgentCore Gateway oauth-protected-resource response breaks Entra ID v2.0 OAuth

**Description:**

> The AgentCore Gateway's `/.well-known/oauth-protected-resource` endpoint returns a `resource`
> field containing the gateway URL (RFC 9728 §2). VS Code reads this field and sends it as a
> legacy `resource` parameter in every token request to Entra ID's v2.0 token endpoint
> (`/oauth2/v2.0/token`). The Entra v2.0 endpoint rejects any request that contains both
> `scope` and `resource` parameters with `AADSTS9010010: The resource parameter provided in
> the request doesn't match with the requested scopes`.
>
> The `resource` field in `oauth-protected-resource` is not required by the MCP specification
> or by RFC 9728. Removing it or making it optional would restore Entra ID v2.0 compatibility
> for all customers using VS Code with CUSTOM_JWT gateways.
>
> Gateway URL pattern affected:
> `https://<id>.gateway.bedrock-agentcore.<region>.amazonaws.com/mcp`
>
> Verified by fetching:
> `https://<id>.gateway.bedrock-agentcore.<region>.amazonaws.com/.well-known/oauth-protected-resource`
>
> Current response (problematic):
> ```json
> { "resource": "https://<id>.gateway.bedrock-agentcore.<region>.amazonaws.com/mcp", ... }
> ```
>
> Expected response (RFC 9728 §2 — `resource` is OPTIONAL):
> ```json
> { "authorization_servers": ["..."], "scopes_supported": [] }
> ```

Both options can be pursued in parallel. Option A gives an immediate working solution.
Option B is the permanent fix that benefits all Entra customers.

---

### Note on VS Code enterpriseManaged

VS Code has an `enterpriseManaged: true` option in `mcp.json` that uses OAuth Identity
Assertion Authorization Grant (ID-JAG / RFC 8693). This does NOT work with Entra ID.
Entra does not support the `urn:ietf:params:oauth:grant-type:token-exchange` grant type
and returns `AADSTS70003` when VS Code attempts the token exchange. The `enterpriseManaged`
feature was designed and tested against Okta, not Entra. Do not use it with Entra ID.

---

## Step 4: Configure VS Code (standard OAuth — use this only if enterprise policy is not available)

Copy the OAuth config template to your VS Code user settings directory:

```bash
# macOS
cp vscode-config/mcp-oauth.json ~/Library/Application\ Support/Code/User/mcp.json

# Linux
cp vscode-config/mcp-oauth.json ~/.config/Code/User/mcp.json

# Windows (PowerShell)
Copy-Item vscode-config\mcp-oauth.json $env:APPDATA\Code\User\mcp.json
```

Open the copied file and fill in your values:

```json
{
  "servers": {
    "mcp-gateway": {
      "url": "YOUR_AGENTCORE_GATEWAY_URL",
      "description": "Centrally governed MCP gateway with Cedar RBAC",
      "authorization": {
        "type": "oauth",
        "clientId": "YOUR_ENTRA_CLIENT_ID",
        "authorizationEndpoint": "https://login.microsoftonline.com/YOUR_TENANT_ID/oauth2/v2.0/authorize",
        "tokenEndpoint": "https://login.microsoftonline.com/YOUR_TENANT_ID/oauth2/v2.0/token",
        "scopes": ["api://YOUR_ENTRA_CLIENT_ID/.default"],
        "redirectUri": "http://127.0.0.1:33418"
      }
    }
  }
}
```

The scopes list must contain only `api://YOUR_ENTRA_CLIENT_ID/.default`. Do NOT include
`openid`, `email`, or `profile` alongside it. Mixing OpenID scopes with an application
scope on the v2.0 endpoint causes Entra to add a legacy `resource` parameter to the
authorization request, which produces the `AADSTS9010010` error. The `.default` scope
alone requests all permissions defined on the App Registration and causes Entra to
include the necessary `openid` claims automatically in the token.

---

## Step 5: Start the server in VS Code

Open the Command Palette (Ctrl+Shift+P / Cmd+Shift+P) and run "MCP: List Servers".
Find "mcp-gateway" and click Start. A browser window opens and prompts for Entra
credentials. After sign-in VS Code automatically exchanges the authorization code for
tokens and the MCP tools become available in Copilot Chat.

If the browser opens but immediately returns an error, work through the checklist below
before anything else.

---

## Troubleshooting checklist

**"AADSTS9010010: The resource parameter provided in the request doesn't match with the requested scopes"**

This error means VS Code is sending both a `scope` parameter and a `resource` parameter in the same token request to Entra. The Entra v2.0 endpoint rejects this combination.

The root cause is the AgentCore Gateway's `/.well-known/oauth-protected-resource` response. It contains a `resource` field with the gateway URL. VS Code reads this endpoint when it first connects to any MCP server and extracts the `resource` field per RFC 9728. It then sends this value as a `resource` parameter in every token request, regardless of what scopes you have configured in `mcp.json`. There is nothing you can change in `mcp.json` alone to prevent this.

The fix is a small local proxy that intercepts the `/.well-known/oauth-protected-resource` response and removes the `resource` field before VS Code sees it.

**Step 1: Install dependencies**

```bash
pip install flask requests
```

**Step 2: Start the proxy**

```bash
GATEWAY_URL=https://YOUR_GATEWAY_ID.gateway.bedrock-agentcore.YOUR_REGION.amazonaws.com/mcp \
python3 npm-package/customer-gateway-proxy/bin/oauth-proxy.py
```

The proxy starts on `http://localhost:8080` by default. To use a different port set `PORT=9090`.

**Step 3: Point VS Code at the proxy instead of the gateway**

Update `mcp.json` to use the proxy URL:

```json
{
  "servers": {
    "mcp-gateway": {
      "url": "http://localhost:8080",
      "authorization": {
        "type": "oauth",
        "clientId": "YOUR_ENTRA_CLIENT_ID",
        "authorizationEndpoint": "https://login.microsoftonline.com/YOUR_TENANT_ID/oauth2/v2.0/authorize",
        "tokenEndpoint": "https://login.microsoftonline.com/YOUR_TENANT_ID/oauth2/v2.0/token",
        "scopes": ["api://YOUR_ENTRA_CLIENT_ID/.default"],
        "redirectUri": "http://127.0.0.1:33418"
      }
    }
  }
}
```

VS Code connects to the proxy on localhost, gets the cleaned metadata without the `resource` field, completes the Entra auth flow correctly, and the proxy forwards all tool calls to the real gateway with the Authorization header intact.

The proxy source is at `npm-package/customer-gateway-proxy/bin/oauth-proxy.py` and includes inline documentation explaining what it does and why.

If you are using a C# client or the Microsoft Dev Toolkit and are receiving a Graph API v1 token instead of your App Registration token, this means the client is requesting the Microsoft Graph resource (`https://graph.microsoft.com`) rather than your App Registration. Make sure the scope points to your App Registration (`api://YOUR_CLIENT_ID/.default`) and not to any Microsoft Graph endpoint.

**"insufficient_scope" even though aud, azp, iss, and scp all look correct**

This is a confirmed service-level incompatibility between AgentCore and Entra ID with no direct configuration workaround today.

**Root cause**

AgentCore's `allowedScopes` validates against the `scope` claim (RFC 6749 standard). Entra ID v2.0 access tokens carry delegated permissions in `scp` (Microsoft non-standard). These are different claim names so AgentCore never finds the value it is looking for.

The natural workaround would be to use `customClaims` with `inboundTokenClaimName: "scp"`, but AgentCore explicitly blocks `scp` as a custom claim name and returns:

```
Custom claim name can't be 'scp'. Please configure claims in the allowed_scopes field
```

This creates a dead end: `allowedScopes` cannot work with Entra tokens, and `customClaims` blocks the workaround. There are two viable paths.

**Path A: Use Entra App Roles instead of delegated scopes (recommended)**

Entra access tokens carry App Role assignments in a `roles` array claim. AgentCore does not block `roles` from `customClaims`. Converting the delegated permission to an App Role makes the token carry a claim that AgentCore can actually check.

In the Entra portal go to your App Registration and open App roles. Create a new App Role with value `access_as_user`, allowed member types set to Users/Groups. Then go to Enterprise Applications, find your App Registration, open Users and Groups, and assign the developer users or groups to the `access_as_user` role.

Update the gateway authorizer to use `customClaims` on `roles`:

```bash
aws bedrock-agentcore-control update-gateway \
  --gateway-identifier YOUR_GATEWAY_ID \
  --region YOUR_REGION \
  --name YOUR_GATEWAY_NAME \
  --role-arn YOUR_GATEWAY_ROLE_ARN \
  --authorizer-type CUSTOM_JWT \
  --authorizer-configuration '{
    "customJWTAuthorizer": {
      "discoveryUrl": "https://login.microsoftonline.com/YOUR_TENANT_ID/v2.0/.well-known/openid-configuration",
      "allowedAudience": ["YOUR_API_CLIENT_ID"],
      "allowedClients": ["YOUR_VSCODE_CLIENT_ID"],
      "customClaims": [
        {
          "inboundTokenClaimName": "roles",
          "inboundTokenClaimValueType": "STRING_ARRAY",
          "authorizingClaimMatchValue": {
            "claimMatchValue": {
              "matchValueStringList": ["access_as_user"]
            },
            "claimMatchOperator": "CONTAINS_ANY"
          }
        }
      ]
    }
  }'
```

To create a new gateway with this configuration from the start, use the `--entra` flag:

```bash
python3 scripts/create-gateway-oauth.py \
  --region YOUR_REGION \
  --cognito-pool-id YOUR_TENANT_ID \
  --cognito-client-id YOUR_API_CLIENT_ID \
  --account-id YOUR_AWS_ACCOUNT_ID \
  --prefix mcp-demo \
  --entra \
  --entra-vscode-client-id YOUR_VSCODE_CLIENT_ID \
  --entra-scope access_as_user
```

**Path B: Remove allowedScopes entirely (fastest unblock)**

Remove `allowedScopes` and `customClaims` from the gateway config. Authentication relies on `allowedAudience`, `allowedClients`, and `discoveryUrl`. Cedar RBAC remains fully enforced for authorization — which tools each team can call is still controlled by Cedar policies.

```bash
aws bedrock-agentcore-control update-gateway \
  --gateway-identifier YOUR_GATEWAY_ID \
  --region YOUR_REGION \
  --name YOUR_GATEWAY_NAME \
  --role-arn YOUR_GATEWAY_ROLE_ARN \
  --authorizer-type CUSTOM_JWT \
  --authorizer-configuration '{
    "customJWTAuthorizer": {
      "discoveryUrl": "https://login.microsoftonline.com/YOUR_TENANT_ID/v2.0/.well-known/openid-configuration",
      "allowedAudience": ["YOUR_API_CLIENT_ID"],
      "allowedClients": ["YOUR_VSCODE_CLIENT_ID"]
    }
  }'
```

To create a gateway without scope checking, use `--entra-no-scope-check`:

```bash
python3 scripts/create-gateway-oauth.py \
  --region YOUR_REGION \
  --cognito-pool-id YOUR_TENANT_ID \
  --cognito-client-id YOUR_API_CLIENT_ID \
  --account-id YOUR_AWS_ACCOUNT_ID \
  --prefix mcp-demo \
  --entra \
  --entra-vscode-client-id YOUR_VSCODE_CLIENT_ID \
  --entra-no-scope-check
```

**AWS support case**

The CloudFormation error message is the key evidence:
`Custom claim name can't be 'scp'. Please configure claims in the allowed_scopes field`

This confirms `scp` is blocked in `customClaims` and users are redirected to `allowedScopes` — which only checks `scope`, a claim Entra does not send. The ask for AWS: either have `allowedScopes` check both `scope` and `scp`, or remove the restriction that prevents `scp` from being used in `customClaims`.

**"insufficient_scope" and the gateway returns WWW-Authenticate with a scope URI containing the CloudFront domain**



The redirect URI VS Code actually used does not match any URI registered on the App
Registration. Open the App Registration in the portal, go to Authentication, and
confirm all three URIs are present:
  http://127.0.0.1:33418
  http://localhost:33418
  vscode://vscode.github-authentication/did-authenticate

The platform type must be "Public client / native (mobile and desktop)". If it was
added as "Web" the PKCE flow will be rejected.

**"AADSTS70011: The provided value for the input parameter 'scope' is not valid"**

Remove the "api://CLIENT_ID/.default" scope from mcp.json temporarily and test with
only "openid email profile". If that works, the App Registration does not yet have an
exposed API scope defined. Go to Expose an API in the portal, add a scope, then restore
the full scope list.

**Tools load but Cedar denies every call**

The team claim is not reaching AgentCore. To confirm, decode the access token at
jwt.io and check whether the "team" or "groups" claim is present. If it is absent,
revisit Step 2 and ensure the claim mapping is saving correctly. Remember that optional
claims sometimes require an admin consent grant before they appear in tokens.

**"Client is not enabled for OAuth2.0 flows"**

The App Registration is configured for client credentials only. Go to Authentication
in the portal and confirm that "Allow public client flows" is set to Yes and that at
least one redirect URI is registered under the public client platform.

**VS Code caches tokens between users**

When testing with multiple identities, VS Code may serve a cached token for the wrong
user. To force a fresh login, open a new VS Code window with a different profile
(File > New Window with Profile) or clear the Entra session cookie in the browser that
VS Code opened.

**The gateway returns 401 even though the JWT looks correct**

Confirm the issuer URL in create-gateway-oauth.py exactly matches the "iss" claim in
the decoded JWT. Entra tokens issued from a personal tenant use a slightly different
issuer path than multi-tenant apps. Run the following to check the gateway's current
authorizer config:

```bash
aws bedrock-agentcore-control get-gateway \
  --gateway-id YOUR_GATEWAY_ID \
  --region us-east-1 \
  --query 'authorizationConfiguration'
```

---

## Cedar policy example for Entra groups

If you chose the groups claim approach from Step 2 Option A, your Cedar policies look
like this. Run setup-cedar-oauth.py and replace the team string values with the Entra
group GUIDs for your Engineering and Support groups:

```cedar
permit(
    principal,
    action == AgentCore::Action::"products-mcp___list_products",
    resource == AgentCore::Gateway::"YOUR_GATEWAY_ARN"
)
when {
    principal.hasTag("groups") &&
    principal.getTag("groups") contains "00000000-0000-0000-0000-ENGINEERING_GUID"
};
```

If you chose Option B (custom "team" claim as a string), the existing Cedar policies in
setup-cedar-oauth.py work without modification. Only the Entra configuration changes.

---

## Related files in this repository

```
infrastructure/cloudformation/oauth-registry-stack.yaml   Cognito variant of the full OAuth stack
vscode-config/mcp-oauth.json                               VS Code mcp.json template for the OAuth path
scripts/create-gateway-oauth.py                            Creates the AgentCore gateway with CUSTOM_JWT auth
scripts/setup-cedar-oauth.py                               Creates Cedar policies and binds them to the gateway
OAUTH_DEMO.md                                              End-to-end demo walkthrough using Cognito
```
