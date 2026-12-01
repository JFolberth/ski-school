# Delivery and operations

## State and deployment prerequisites

Each root has an independent remote state key:

| Root | Key |
| --- | --- |
| Logging | `ski-school-logging.tfstate` |
| Registry | `ski-school-registry.tfstate` |
| Foundry | `ski-school-foundry.tfstate` |
| Gateway | `ski-school-gateway.tfstate` |
| Backend | `ski-school-backend.tfstate` |
| Frontend | `ski-school-frontend.tfstate` |
| Global Front Door | `ski-school-global.tfstate` |

The same root key is used in each environment's separate storage account.
Backend settings are supplied at initialization separately from explicitly
selected root `.tfvars`; the latter do not configure the backend. Root
`dev.tfvars` files are checked-in **non-secret** inputs. Never commit secrets,
backend credentials, Terraform state, plans, or `.terraform/`; restrict access
to encrypted state and use identity-based access and locking.

State infrastructure bootstrap and ownership are not established by these
roots. Before bootstrap or migration, agree how its infrastructure is managed,
how initial state is secured and how it migrates to locked remote state, and
obtain explicit approval. Do not silently use local state. Historical migration
notes are not evidence that a migration has completed; inspect the target
before taking action.

Before any deployment, cloud write, backend migration or state mutation,
identify tenant, subscription, resource group and environment, review the
plan, cost and material risks, and obtain explicit approval for that target and
operation. Stop for unexpected targets, replacements or destructive changes.
Do not force-unlock, remove state entries or delete cloud resources as a
shortcut. See [historical prerequisites and recovery](../infra/README.md)
and each scope's inputs and dependencies.

## GitHub Actions

Root-specific CI and CD entry points are path-filtered. The reusable Terraform
checks package shared modules and validate the root and its referenced modules
before planning; deployment verifies the source and module artifacts, makes a
fresh plan, and applies when needed. Backend and frontend add verified image
publication. Foundry packages and deploys toolbox source separately after its
infrastructure deployment.

### Full-solution deployment order and prerequisites

The manual solution workflow serializes root deployments because each stage
uses resources, identifiers, or a functioning service established by earlier
stages. This is orchestration between existing independent states, not
Terraform cross-state dependency discovery.

| Stage | Prerequisite established earlier | Why it runs here |
| --- | --- | --- |
| Logging | Existing remote state and deployment access. | Creates the shared Log Analytics and Azure Monitor workspaces. Their resource IDs are explicit inputs to Registry, Foundry, Gateway, Backend, Frontend, and Front Door diagnostics or telemetry. |
| Registry | Logging workspace. | Registry diagnostics need the workspace. Registry must exist before Foundry: Foundry reads its permission mode and creates the Foundry project image-pull grant against that registry. |
| Foundry and toolboxes | Logging workspace and Registry. | Foundry configures diagnostics and its project image-pull grant, then creates the account, project, and model deployments used by Gateway and Backend. Toolbox publication follows successful Foundry infrastructure deployment. |
| Gateway | Foundry account and model deployment, plus Logging. | Gateway registers the Foundry model provider/deployment and telemetry destination. It creates the model alias and tool servers that Backend references when configuring the agent and its caller grants. Gateway continues to use the toolbox URL pinned in `infra/gateway/dev.tfvars`; the new toolbox publication does not change that pin. |
| Backend release | Registry, Foundry project, and Gateway alias/tool servers. | Backend publishes an image to the existing registry, deploys the hosted agent into the Foundry project, and configures its Gateway and telemetry grants. It verifies the candidate before promoting it. Frontend configuration refers to this existing agent resource ID, so Backend must be deployed and verified first. Backend has its own state but does not create a separate resource group. |
| Frontend | Registry, Logging, and the deployed Backend agent. | Frontend publishes the site and bridge images, configures the Container Apps environment and telemetry, and grants its runtime identity access to the agent. Its external Container App ingress must exist before Front Door can read the origin hostname. The frontend keeps the checked-in static Front Door origin allowlist. |
| Front Door | Frontend external ingress and Logging workspace. | Front Door reads the existing Container App ingress FQDN and configures it as an origin; its diagnostics also use the shared workspace. Running it last ensures the frontend origin is present. An endpoint change still requires a separate approved frontend allowlist update. |

This sequence assumes the existing dev state, identities, access grants, and
service prerequisites are already in place. In particular, Foundry's current
configuration includes Gateway and telemetry principal IDs; this ordered
deployment does not bootstrap a missing identity or resolve staged identity
handoffs. Review [infrastructure prerequisites](../infra/README.md) before
using it to provision a new environment.

The [solution workflow](../.github/workflows/solution-deploy.yml) adds two
entry points for the existing dev environment. A manual run on `main` deploys
the whole solution in dependency order: Logging, Registry, Foundry and
toolboxes, Gateway, Backend (including candidate verification and promotion),
Frontend, then Front Door. The standalone component workflows remain available
with their existing triggers and behavior. The full-solution run reuses their
checks and deployments, along with one shared Terraform-modules artifact.

The solution workflow also runs every Monday at 05:00
`America/New_York` as plan-only CI. It checks/builds the components and makes
independent Terraform plans against existing dev resources; it does not apply
infrastructure, push images to the registry, publish toolboxes to Foundry, or
promote an agent. CI still builds and uploads image archives and toolbox-source
artifacts to the GitHub Actions run; these are verification inputs, not
registry images or deployed toolboxes. Terraform plans are previews, not
simulated applies: they read existing resources and propose changes but cannot
guarantee apply-time permissions, quota, service availability, or runtime
behavior. Separate root plans cannot model resources that another root would
create. A successful scheduled run is evidence that the checks and plans
passed, not that a deployment would succeed.

Manual solution deployment requires the Front Door opt-in described below.
Both modes require the configured remote backends, identities, permissions,
and service prerequisites. Some roots additionally require their state blob to
exist before planning or deployment; the workflow does not bootstrap backends,
create missing state blobs, or migrate state.
Gateway continues using the toolbox endpoint pinned in `infra/gateway/dev.tfvars`.
The frontend retains its configured static Front Door origin; changing the
Front Door endpoint requires a separate approved configuration update.

| Scope | Pull-request checks | Main-branch release |
| --- | --- | --- |
| Logging | [logging CI](../.github/workflows/logging-ci.yml) | [logging CD](../.github/workflows/logging-cd.yml) |
| Registry | [registry CI](../.github/workflows/registry-ci.yml) | [registry CD](../.github/workflows/registry-cd.yml) |
| Foundry | [Foundry CI](../.github/workflows/foundry-ci.yml) | [Foundry CD](../.github/workflows/foundry-cd.yml) |
| Gateway | [gateway CI](../.github/workflows/gateway-ci.yml) | [gateway CD](../.github/workflows/gateway-cd.yml) |
| Backend | [backend CI](../.github/workflows/backend-ci.yml) | [backend CD](../.github/workflows/backend-cd.yml) |
| Frontend | [frontend CI](../.github/workflows/frontend-ci.yml) | [frontend CD](../.github/workflows/frontend-cd.yml) |
| Global Front Door | [Front Door CI](../.github/workflows/frontdoor-ci.yml) | [Front Door CD](../.github/workflows/frontdoor-cd.yml) |

Path filters mean a workflow may not run on an unrelated change; skipped checks
are not passing evidence. Checked-in callers select `dev`. The workflow files
do not establish live GitHub Environment approval rules, Azure permissions,
deployment health, or that a run succeeded.

GitHub OIDC authenticates a deployment identity through the selected GitHub
Environment; Azure RBAC and state blob permissions are separate requirements.
Image publication, project image pull, agent runtime, and frontend runtime use
distinct identities and scopes. See [workflow identity and release details](../.github/workflows/README.md)
for the role inventory, trust conditions, state migration caveats and backend
promotion sequence.

### Front Door CI and opt-in CD

Front Door CI runs on PRs targeting `main`; Front Door CD runs on pushes to
`main`. Both filter on `infra/frontdoor/**`, shared modules, the two Front Door workflows,
reusable Terraform workflows and the listed Terraform composite actions. A
frontend-only change does not trigger global delivery, and a global-only
change does not trigger frontend delivery. Shared-module changes can trigger
both. See the [CI](../.github/workflows/frontdoor-ci.yml) and
[CD](../.github/workflows/frontdoor-cd.yml) filters; path-filtered skips are not
evidence of success.

Both callers pass the global root, key, artifact prefix and a dev-only target
manifest with the expected global resource group to
[`reusable-terraform-checks`](../.github/workflows/reusable-terraform-checks.yml).
It invokes [module publication](../.github/workflows/reusable-terraform-modules.yml),
the [plan workflow](../.github/workflows/reusable-terraform-plan.yml), and
root [source packaging](../.github/actions/terraform-source-artifact/action.yml).
The plan validates the target matrix; for main pushes and same-repository
human PRs it checks recursive formatting, initializes without the backend and
validates, then authenticates and plans with the selected `dev.tfvars` and
remote backend. Fork and bot PRs skip the plan and root source publication;
they do not get a live Terraform plan from this workflow. The plan reads the
existing frontend ingress and therefore requires Azure read access even when
the global state is new. The global caller does **not** require an existing
state blob; it never migrates state automatically. Caller concurrency does
not cancel an in-progress run; plan and deploy also share a concurrency group
derived from the repository, backend coordinates and state key.

The Front Door CD deploy job requires successful checks **and**
`ENABLE_GLOBAL_FRONT_DOOR_DEPLOYMENT == 'true'` on a main push or a manual
solution run; otherwise it is skipped. The solution workflow fails its
preflight when the opt-in is absent, rather than reporting a complete
deployment after skipping Front Door. The condition is evaluated on the
caller job, before the called deployment job selects an environment, so
configure this opt-in as a repository or organization variable available to
the caller, not solely as a `dev` environment variable. The setting's actual
value is not in this repository. This gate does not stop preceding checks and
authenticated plans, and it does not gate the separate frontend workflow.

The [deployment callee](../.github/workflows/reusable-terraform-deploy.yml)
receives source and module artifact IDs, SHA-256 digests and the validated
manifest from checks. It verifies run, revision, archive hashes and manifests,
validates the extracted source, signs in, and makes a fresh private plan.
The [plan action](../.github/actions/terraform-plan-artifact/action.yml)
checks tenant, subscription, environment, resource-group scope and blocks
deletes or replacements; it applies the saved fresh plan only on main when
there are changes, otherwise it skips apply. Plans and diagnostics are not
published as artifacts. This path provisions infrastructure only: it does not
build or push frontend images or publish agent versions. Frontend CD has
separate image publication and Terraform deployment stages.

Workflow permissions default to `contents: read`; plan jobs additionally use
`id-token: write`, and deployment also uses `actions: read` for artifacts. The
plan and deploy jobs select the `dev` GitHub Environment and read the Azure
client, tenant and subscription configuration variables. OIDC federation and
Azure RBAC must permit state blob access, frontend read and the relevant global
resource operations; creating the resource group requires appropriate
subscription scope. Neither authentication nor environment approvals,
protections or actual permissions can be verified from these files. References:
[workflow filters and permissions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax),
[environment rules](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments),
[variables context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#vars-context),
[Azure OIDC](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-azure),
[checkout v7](https://github.com/actions/checkout/tree/v7),
[upload-artifact v7](https://github.com/actions/upload-artifact/tree/v7),
[setup-terraform v4](https://github.com/hashicorp/setup-terraform/tree/v4),
and [Azure login v3](https://github.com/Azure/login/tree/v3).

References: [Terraform Azure Blob backend](https://developer.hashicorp.com/terraform/language/backend/azurerm),
[GitHub reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows),
and [GitHub OIDC with Azure](https://docs.github.com/en/actions/deployment/security-hardening-your-deployments/configuring-openid-connect-in-azure).
