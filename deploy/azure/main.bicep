// Everything Sparrow has on Azure. `deploy/azure/setup.sh` runs this; running it
// again changes only what is different. Two groups: `sparrow` (the office and the
// database) and `sparrow-rooms` (one container per project, made and deleted by
// the office, which may touch nothing outside that group).
targetScope = 'subscription'

param location string
@description('Some regions refuse new databases; it may be in a region next door.')
param databaseLocation string = location
param group string = 'sparrow'
@description('2 CPUs and 4 GB: RUNNING.md 6.9 says why not less.')
param vmSize string = 'Standard_B2als_v2'
@description('The one address that may use SSH.')
param myIp string
param sshKey string
@secure()
@description('Only when the database is new, or its password changes.')
param databasePassword string = ''
@description('The front door\'s service principal; empty when there is none yet.')
param frontDoorPrincipal string = ''
@description('Standard is free for 12 months with Azure for Students. Basic costs about $5 a month.')
@allowed(['Basic', 'Standard'])
param registryTier string = 'Standard'

var unique = uniqueString(subscription().id, group)

resource officeGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: group
  location: location
}
resource roomsGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: '${group}-rooms'
  location: location
}

// What each program may do. Nothing else, to nothing else.
resource selfOff 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(subscription().id, group, 'self-off')
  properties: {
    roleName: 'Sparrow self off ${unique}'
    description: 'The office machine may switch itself off.'
    type: 'CustomRole'
    assignableScopes: [officeGroup.id]
    permissions: [{ actions: ['Microsoft.Compute/virtualMachines/deallocate/action'] }]
  }
}
resource roomKeeper 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(subscription().id, group, 'room-keeper')
  properties: {
    roleName: 'Sparrow room keeper ${unique}'
    description: 'The office may make and delete rooms.'
    type: 'CustomRole'
    assignableScopes: [roomsGroup.id]
    permissions: [
      {
        actions: [
          'Microsoft.App/containerApps/read'
          'Microsoft.App/containerApps/write'
          'Microsoft.App/containerApps/delete'
          'Microsoft.App/managedEnvironments/read'
          'Microsoft.App/managedEnvironments/join/action'
        ]
      }
    ]
  }
}
resource frontDoor 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(subscription().id, group, 'front-door')
  properties: {
    roleName: 'Sparrow front door ${unique}'
    description: 'Start the office, switch it off, see whether it is on.'
    type: 'CustomRole'
    assignableScopes: [officeGroup.id]
    permissions: [
      {
        actions: [
          'Microsoft.Compute/virtualMachines/start/action'
          'Microsoft.Compute/virtualMachines/deallocate/action'
          'Microsoft.Compute/virtualMachines/instanceView/read'
        ]
      }
    ]
  }
}
resource roomSweeper 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(subscription().id, group, 'room-sweeper')
  properties: {
    roleName: 'Sparrow room sweeper ${unique}'
    description: 'Delete rooms that were left behind when the office is off.'
    type: 'CustomRole'
    assignableScopes: [roomsGroup.id]
    permissions: [
      {
        actions: ['Microsoft.App/containerApps/read', 'Microsoft.App/containerApps/delete']
      }
    ]
  }
}

module office 'office.bicep' = {
  scope: officeGroup
  name: 'office'
  params: {
    location: location
    name: group
    vmSize: vmSize
    myIp: myIp
    sshKey: sshKey
    dnsLabel: '${group}-${unique}'
    selfOffRole: selfOff.id
    frontDoorRole: frontDoor.id
    frontDoorPrincipal: frontDoorPrincipal
  }
}
module database 'database.bicep' = {
  scope: officeGroup
  name: 'database'
  params: {
    location: databaseLocation
    name: '${group}-db-${unique}'
    password: databasePassword
    officeIp: office.outputs.ip
  }
}
module rooms 'rooms.bicep' = {
  scope: roomsGroup
  name: 'rooms'
  params: {
    location: location
    registryName: 'sparrow${unique}'
    registryTier: registryTier
    keeperRole: roomKeeper.id
    keeperPrincipal: office.outputs.principal
    sweeperRole: roomSweeper.id
    sweeperPrincipal: frontDoorPrincipal
  }
}

output vm string = office.outputs.vm
output ip string = office.outputs.ip
output host string = office.outputs.host
output database string = database.outputs.host
output registry string = rooms.outputs.registry
output registryServer string = rooms.outputs.server
output environment string = rooms.outputs.environment
output roomsGroup string = roomsGroup.id
