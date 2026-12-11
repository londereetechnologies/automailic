// Automailic, customer-hosted on Azure: one VM in the CUSTOMER's subscription.
//
// What this creates (all in one resource group):
//   * a user-assigned managed identity, the only principal granted anything here
//     (Key Vault Secrets User on this vault, nothing else);
//   * a Key Vault (RBAC, soft delete + purge protection) holding the encryption root and,
//     optionally, the model API key;
//   * an Ubuntu 24.04 VM (Trusted Launch) running the signed Automailic image behind Caddy (HTTPS
//     with an automatic Let's Encrypt certificate), configured from its own tags;
//   * a separate managed data disk for the workspace (SQLite on a local block disk, as
//     docs/container-deployment.md §5 requires), kept when the VM is deleted;
//   * a VNet, an NSG (80/443 open; SSH closed unless you open it) and a static public IP
//     with an Azure DNS name.
//
// It grants NO role to any maintainer identity and sends no telemetry anywhere.
// See docs/customer-hosted.md for the full install, upgrade and backup procedure.

targetScope = 'resourceGroup'

// ---------------------------------------------------------------------------------------
// The release you run
// ---------------------------------------------------------------------------------------

@description('The Automailic image, pinned by digest, e.g. ghcr.io/londereetechnologies/automailic@sha256:…. The VM refuses a tag or an unsigned image.')
param image string

@description('Regular expression the image signature\'s certificate identity must match. The default accepts only this project\'s release workflow at a v* tag. Change it only if you build and sign your own images.')
param signerIdentityRegexp string = '^https://github\\.com/londereetechnologies/automailic/\\.github/workflows/release\\.yml@refs/tags/v'

@description('OIDC issuer of the signing identity (GitHub Actions).')
param signerOidcIssuer string = 'https://token.actions.githubusercontent.com'

@description('Caddy (TLS front end) image, pinned by digest.')
param caddyImage string = 'caddy:2@sha256:ba5419d52b77fc3e52d78418342ed27f009d9d36dbae790d12a5dfbbde1b4ab7'

// ---------------------------------------------------------------------------------------
// Your settings
// ---------------------------------------------------------------------------------------

@description('Azure region. Defaults to the resource group\'s region.')
param location string = resourceGroup().location

@description('Prefix for resource names.')
@minLength(3)
@maxLength(16)
param namePrefix string = 'automailic'

@description('DNS label for the public IP: the server is reachable at https://<dnsLabel>.<location>.cloudapp.azure.com. Must be unique in the region.')
@minLength(3)
@maxLength(63)
param dnsLabel string

@description('Optional: your own hostname (e.g. mail-agent.example.com). Create a CNAME from it to the Azure DNS name BEFORE deploying, so the certificate can be issued.')
param customHostname string = ''

@description('Directory (tenant) ID of the Entra app you sign in with. A specific directory, never "common".')
param entraTenantId string

@description('Application (client) ID of that Entra app (single-page application, redirect URI = the "signInRedirectUri" output).')
param entraClientId string

@description('Your sign-in account\'s email / UPN. This account becomes the workspace owner.')
param ownerEmail string

@description('Optional model endpoint, e.g. https://api.anthropic.com. Can also be set in the web UI.')
param agentBaseUrl string = ''

@description('Optional model name. Can also be set in the web UI.')
param agentModel string = ''

@description('FIRST DEPLOYMENT ONLY: the encryption root, base64 of 32 random bytes (openssl rand -base64 32). Leave empty on later deployments so the stored key is never replaced.')
@secure()
param masterKey string = ''

@description('Optional model API key, stored in Key Vault. Leave empty to keep the stored one, or to enter the key in the web UI instead.')
@secure()
param llmApiKey string = ''

@description('Turn on Microsoft Graph push notifications to https://<host>/api/mail/webhooks/graph (otherwise mail is polled).')
param enableGraphPush bool = false

@description('VM size. Two vCPUs and 4 GB RAM is enough for one workspace.')
param vmSize string = 'Standard_B2s'

@description('Size of the data disk (mail, attachments, search index), in GB.')
@minValue(16)
param dataDiskSizeGB int = 64

@description('Put a delete lock on the data disk.')
param lockDataDisk bool = true

@description('Admin user for SSH (break-glass only).')
param adminUsername string = 'azureuser'

@description('SSH public key for the admin user. Azure requires one for a Linux VM; SSH stays closed unless sshSourceAddressPrefix is set.')
param adminSshPublicKey string

@description('Optional source address/CIDR allowed to reach SSH (port 22). Empty = SSH closed. Prefer `az vm run-command` for maintenance.')
param sshSourceAddressPrefix string = ''

@description('Your own tags, added to every resource.')
param tags object = {}

// ---------------------------------------------------------------------------------------

var suffix = uniqueString(resourceGroup().id)
var keyVaultName = take('kv-${namePrefix}-${suffix}', 24)
var hostname = empty(customHostname) ? '${dnsLabel}.${location}.cloudapp.azure.com' : customHostname
var keyVaultSecretsUserRole = '4633458b-17de-408a-b874-0445c86b69e6'

// cloud-init holds only scripts (embedded from vm/); settings travel as VM tags and secrets
// stay in Key Vault, so cloud-init never changes between deployments.
var cloudInit = replace(
  replace(
    replace(
      replace(
        replace(
          loadTextContent('vm/cloud-init.yaml'),
          '__PREPARE_DISK_B64__',
          loadFileAsBase64('vm/prepare-disk.sh')
        ),
        '__INSTALL_COSIGN_B64__',
        loadFileAsBase64('vm/install-cosign.sh')
      ),
      '__START_B64__',
      loadFileAsBase64('vm/start.sh')
    ),
    '__COMPOSE_B64__',
    loadFileAsBase64('vm/compose.yaml')
  ),
  '__SERVICE_B64__',
  loadFileAsBase64('vm/automailic.service')
)

var sshRule = [
  {
    name: 'allow-ssh'
    properties: {
      priority: 120
      direction: 'Inbound'
      access: 'Allow'
      protocol: 'Tcp'
      sourceAddressPrefix: sshSourceAddressPrefix
      sourcePortRange: '*'
      destinationAddressPrefix: '*'
      destinationPortRange: '22'
    }
  }
]

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${namePrefix}'
  location: location
  tags: tags
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: keyVaultName
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: {
      family: 'A'
      name: 'standard'
    }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    enablePurgeProtection: true
    publicNetworkAccess: 'Enabled'
  }
}

resource masterKeySecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = if (!empty(masterKey)) {
  parent: vault
  name: 'automailic-master-key'
  properties: {
    value: masterKey
    contentType: 'Automailic encryption root (base64, 32 bytes)'
  }
}

resource llmApiKeySecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = if (!empty(llmApiKey)) {
  parent: vault
  name: 'automailic-llm-api-key'
  properties: {
    value: llmApiKey
    contentType: 'Model provider API key'
  }
}

resource vaultSecretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, identity.id, keyVaultSecretsUserRole)
  scope: vault
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRole)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource nsg 'Microsoft.Network/networkSecurityGroups@2024-01-01' = {
  name: 'nsg-${namePrefix}'
  location: location
  tags: tags
  properties: {
    securityRules: concat(
      [
        {
          name: 'allow-https'
          properties: {
            priority: 100
            direction: 'Inbound'
            access: 'Allow'
            protocol: 'Tcp'
            sourceAddressPrefix: 'Internet'
            sourcePortRange: '*'
            destinationAddressPrefix: '*'
            destinationPortRange: '443'
          }
        }
        {
          // Let's Encrypt HTTP-01 challenge and the HTTP → HTTPS redirect.
          name: 'allow-http-acme'
          properties: {
            priority: 110
            direction: 'Inbound'
            access: 'Allow'
            protocol: 'Tcp'
            sourceAddressPrefix: 'Internet'
            sourcePortRange: '*'
            destinationAddressPrefix: '*'
            destinationPortRange: '80'
          }
        }
      ],
      empty(sshSourceAddressPrefix) ? [] : sshRule
    )
  }
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-01-01' = {
  name: 'vnet-${namePrefix}'
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: ['10.40.0.0/24']
    }
    subnets: [
      {
        name: 'default'
        properties: {
          addressPrefix: '10.40.0.0/26'
          networkSecurityGroup: {
            id: nsg.id
          }
        }
      }
    ]
  }
}

resource publicIp 'Microsoft.Network/publicIPAddresses@2024-01-01' = {
  name: 'pip-${namePrefix}'
  location: location
  tags: tags
  sku: {
    name: 'Standard'
  }
  properties: {
    publicIPAllocationMethod: 'Static'
    dnsSettings: {
      domainNameLabel: dnsLabel
    }
  }
}

resource nic 'Microsoft.Network/networkInterfaces@2024-01-01' = {
  name: 'nic-${namePrefix}'
  location: location
  tags: tags
  properties: {
    ipConfigurations: [
      {
        name: 'ipconfig1'
        properties: {
          privateIPAllocationMethod: 'Dynamic'
          subnet: {
            id: vnet.properties.subnets[0].id
          }
          publicIPAddress: {
            id: publicIp.id
          }
        }
      }
    ]
  }
}

resource dataDisk 'Microsoft.Compute/disks@2024-03-02' = {
  name: 'disk-${namePrefix}-data'
  location: location
  tags: tags
  sku: {
    name: 'Premium_LRS'
  }
  properties: {
    creationData: {
      createOption: 'Empty'
    }
    diskSizeGB: dataDiskSizeGB
  }
}

resource dataDiskLock 'Microsoft.Authorization/locks@2020-05-01' = if (lockDataDisk) {
  name: 'keep-automailic-data'
  scope: dataDisk
  properties: {
    level: 'CanNotDelete'
    notes: 'Holds the Automailic workspace (mail, program, encrypted secrets). Remove this lock deliberately before deleting the disk.'
  }
}

resource vm 'Microsoft.Compute/virtualMachines@2024-07-01' = {
  name: 'vm-${namePrefix}'
  location: location
  // start.sh reads these on every start; redeploying with new values + a service restart is
  // how settings change and how an upgrade (a new image digest) is applied.
  tags: union(tags, {
    'automailic-image': image
    'automailic-signer-identity-regexp': signerIdentityRegexp
    'automailic-signer-oidc-issuer': signerOidcIssuer
    'automailic-caddy-image': caddyImage
    'automailic-hostname': hostname
    'automailic-key-vault': vault.name
    // The resource ID (known before deployment; tags can't use the client ID, which isn't).
    'automailic-identity-resource-id': identity.id
    'automailic-entra-tenant-id': entraTenantId
    'automailic-entra-client-id': entraClientId
    'automailic-owner-email': ownerEmail
    'automailic-agent-base-url': agentBaseUrl
    'automailic-agent-model': agentModel
    'automailic-graph-push': enableGraphPush ? 'true' : 'false'
  })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    hardwareProfile: {
      vmSize: vmSize
    }
    securityProfile: {
      securityType: 'TrustedLaunch'
      uefiSettings: {
        secureBootEnabled: true
        vTpmEnabled: true
      }
    }
    storageProfile: {
      imageReference: {
        publisher: 'Canonical'
        offer: 'ubuntu-24_04-lts'
        sku: 'server'
        version: 'latest'
      }
      osDisk: {
        createOption: 'FromImage'
        deleteOption: 'Delete'
        managedDisk: {
          storageAccountType: 'Premium_LRS'
        }
      }
      dataDisks: [
        {
          lun: 0
          createOption: 'Attach'
          deleteOption: 'Detach'
          managedDisk: {
            id: dataDisk.id
          }
        }
      ]
    }
    osProfile: {
      computerName: namePrefix
      adminUsername: adminUsername
      customData: base64(cloudInit)
      linuxConfiguration: {
        disablePasswordAuthentication: true
        ssh: {
          publicKeys: [
            {
              path: '/home/${adminUsername}/.ssh/authorized_keys'
              keyData: adminSshPublicKey
            }
          ]
        }
      }
    }
    networkProfile: {
      networkInterfaces: [
        {
          id: nic.id
        }
      ]
    }
    diagnosticsProfile: {
      bootDiagnostics: {
        enabled: true
      }
    }
  }
  dependsOn: [
    // The VM reads the key on first boot: the role and the secret must exist by then.
    vaultSecretsUser
    masterKeySecret
  ]
}

@description('Open this to use Automailic.')
output url string = 'https://${hostname}/ui'

@description('Register this exact URI on the Entra app (Single-page application platform).')
output signInRedirectUri string = 'https://${hostname}/ui'

@description('Azure DNS name of the public IP (CNAME target for customHostname).')
output azureFqdn string = publicIp.properties.dnsSettings.fqdn

output keyVaultName string = vault.name
output vmName string = vm.name
