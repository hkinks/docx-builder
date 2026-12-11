// docx-builder on Azure Container Apps with BACKEND=azure (docs/scaling-plan.md section 2.1, phase F).
// Storage Queue + Blob for queue/state/files, managed identity everywhere (no storage keys), workers scaled
// by KEDA on queue length, and the sandbox executor as an internal app without secrets.
//   az deployment group create -g <rg> -f deploy/azure/main.bicep -p image=<registry>/docx-builder:tag \
//      apiToken=<token> executorToken=<token> anthropicApiKey=<key>
param location string = resourceGroup().location
param name string = 'docx'
param image string
@secure()
param apiToken string
@secure()
param executorToken string
@secure()
param anthropicApiKey string
param llmModel string = 'claude-sonnet-5-5'

var storageName = toLower('${name}${uniqueString(resourceGroup().id)}')
var queueReader = '19e7f393-937e-4f77-808e-94535e297925'   // Storage Queue Data Reader (scaler)
var queueContributor = '974c5e8b-45b9-4653-ba55-5f855dd0fb88' // Storage Queue Data Contributor
var blobContributor = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'  // Storage Blob Data Contributor

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  sku: {name: 'Standard_LRS'}
  kind: 'StorageV2'
  properties: {allowSharedKeyAccess: false, minimumTlsVersion: 'TLS1_2', allowBlobPublicAccess: false}
}

resource lifecycle 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {policy: {rules: [{
    name: 'expire-job-data'
    enabled: true
    type: 'Lifecycle'
    definition: {
      filters: {blobTypes: ['blockBlob'], prefixMatch: ['${name}/jobs/']}
      actions: {baseBlob: {delete: {daysAfterModificationGreaterThan: 2}}}   // fallback behind the janitor
    }
  }]}}
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${name}-id'
  location: location
}

resource roles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for role in [queueReader, queueContributor, blobContributor]: {
  name: guid(storage.id, identity.id, role)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', role)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}]

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${name}-logs'
  location: location
  properties: {sku: {name: 'PerGB2018'}, retentionInDays: 30}
}

resource env 'Microsoft.App/managedEnvironments@2025-01-01' = {
  name: '${name}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {customerId: logs.properties.customerId, sharedKey: logs.listKeys().primarySharedKey}
    }
  }
}

var common = [
  {name: 'BACKEND', value: 'azure'}
  {name: 'AZURE_STORAGE_ACCOUNT', value: storage.name}
  {name: 'AZURE_NAME', value: name}
  {name: 'AZURE_CLIENT_ID', value: identity.properties.clientId}
  {name: 'ENV_FILE', value: '/nonexistent'}
]

resource executor 'Microsoft.App/containerApps@2025-01-01' = {
  name: '${name}-executor'
  location: location
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      ingress: {external: false, targetPort: 8000, transport: 'http'}   // internal only
      secrets: [{name: 'executor-token', value: executorToken}]
    }
    template: {
      containers: [{
        name: 'executor'
        image: image
        resources: {cpu: json('2.0'), memory: '4Gi'}
        env: [
          {name: 'ROLE', value: 'executor'}
          {name: 'ENV_FILE', value: '/nonexistent'}
          {name: 'SANDBOX_SLOTS', value: '2'}
          {name: 'EXECUTOR_TOKEN', secretRef: 'executor-token'}
        ]
      }]
      scale: {minReplicas: 1, maxReplicas: 10, rules: [{name: 'http', http: {metadata: {concurrentRequests: '2'}}}]}
    }
  }
}

resource api 'Microsoft.App/containerApps@2025-01-01' = {
  name: '${name}-api'
  location: location
  identity: {type: 'UserAssigned', userAssignedIdentities: {'${identity.id}': {}}}
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      ingress: {external: true, targetPort: 8000, transport: 'http'}
      secrets: [{name: 'api-token', value: apiToken}]
    }
    template: {
      containers: [{
        name: 'api'
        image: image
        resources: {cpu: json('0.5'), memory: '1Gi'}
        env: concat(common, [
          {name: 'ROLE', value: 'api'}
          {name: 'API_TOKEN', secretRef: 'api-token'}
          {name: 'RESULT_REDIRECT', value: '1'}   // downloads go to a short-lived user-delegation SAS URL
        ])
        probes: [{type: 'Readiness', httpGet: {path: '/readyz', port: 8000}}]
      }]
      scale: {minReplicas: 1, maxReplicas: 5, rules: [{name: 'http', http: {metadata: {concurrentRequests: '50'}}}]}
    }
  }
  dependsOn: [roles]
}

resource worker 'Microsoft.App/containerApps@2025-01-01' = {
  name: '${name}-worker'
  location: location
  identity: {type: 'UserAssigned', userAssignedIdentities: {'${identity.id}': {}}}
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      secrets: [
        {name: 'executor-token', value: executorToken}
        {name: 'anthropic-api-key', value: anthropicApiKey}
      ]
    }
    template: {
      terminationGracePeriodSeconds: 60
      containers: [{
        name: 'worker'
        image: image
        resources: {cpu: json('0.5'), memory: '1Gi'}
        env: concat(common, [
          {name: 'ROLE', value: 'worker'}
          {name: 'LLM_PROVIDER', value: 'anthropic'}
          {name: 'LLM_MODEL', value: llmModel}
          {name: 'ANTHROPIC_API_KEY', secretRef: 'anthropic-api-key'}
          {name: 'LLM_CONCURRENCY', value: '8'}
          {name: 'SHUTDOWN_GRACE_S', value: '45'}
          {name: 'EXECUTOR_URL', value: 'https://${executor.properties.configuration.ingress.fqdn}'}
          {name: 'EXECUTOR_TOKEN', secretRef: 'executor-token'}
        ])
      }]
      scale: {
        minReplicas: 0
        maxReplicas: 20
        rules: [for q in ['p0', 'p1']: {
          name: 'queue-${q}'
          azureQueue: {accountName: storage.name, queueName: '${name}-${q}', queueLength: 4, identity: identity.id}
        }]
      }
    }
  }
  dependsOn: [roles]
}

output apiUrl string = 'https://${api.properties.configuration.ingress.fqdn}'
output storageAccount string = storage.name
