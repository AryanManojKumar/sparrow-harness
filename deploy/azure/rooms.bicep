// Where the rooms are: an empty Container Apps environment, which costs nothing
// by itself, and the store their image comes from. The rooms themselves are made
// by the office (backend/src/sparrow/rooms.py).
//
// No network of our own on purpose: Azure then bills a load balancer and public
// addresses all month, more than the whole office costs. So a room has a public
// name; it answers only the office's address, and only with its password.
param location string
param registryName string
param registryTier string
param keeperRole string
param keeperPrincipal string
param sweeperRole string
param sweeperPrincipal string

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: 'rooms'
  location: location
  properties: {
    // No log store: rooms run strangers' code, and Azure bills what it prints.
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
  }
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: registryName
  location: location
  sku: { name: registryTier }
  properties: { adminUserEnabled: false }
}
// The office's login for the image can read that one image and change nothing.
resource readOnly 'Microsoft.ContainerRegistry/registries/scopeMaps@2023-07-01' = {
  parent: registry
  name: 'read-room'
  properties: {
    actions: ['repositories/sparrow-room/content/read', 'repositories/sparrow-room/metadata/read']
  }
}
resource login 'Microsoft.ContainerRegistry/registries/tokens@2023-07-01' = {
  parent: registry
  name: 'rooms'
  properties: { scopeMapId: readOnly.id, status: 'enabled' }
}

resource keeper 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(resourceGroup().id, keeperRole, keeperPrincipal)
  properties: {
    roleDefinitionId: keeperRole
    principalId: keeperPrincipal
    principalType: 'ServicePrincipal'
  }
}
resource sweeper 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(sweeperPrincipal)) {
  name: guid(resourceGroup().id, sweeperRole, sweeperPrincipal)
  properties: {
    roleDefinitionId: sweeperRole
    principalId: sweeperPrincipal
    principalType: 'ServicePrincipal'
  }
}

output environment string = environment.id
output registry string = registry.name
output server string = registry.properties.loginServer
